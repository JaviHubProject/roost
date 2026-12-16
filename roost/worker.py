"""Bucle de tareas programadas: clasificar, alertas, resumen diario, limpieza y copia de seguridad.

Recarga la configuración en cada vuelta, así los cambios en config/ se aplican
sin reiniciar. Los errores de una cuenta no paran las demás.

- Cada vuelta deja su latido en data/roost.db (ver roost/health.py): lo mira el healthcheck
  del contenedor (`roost health`) y el panel, que avisa si el worker no da señales.
- Si una cuenta falla `alerts.errors_after` veces seguidas, avisa por ntfy (y otra vez cuando
  vuelve a funcionar).
- Con `general.idle`, un hilo por cuenta espera correo nuevo con IMAP IDLE y lo clasifica en
  cuanto llega; la clasificación periódica sigue de respaldo.
"""

from __future__ import annotations

import logging
import signal
import threading
import time
from datetime import datetime, timezone

from roost import backup, health
from roost import db as dbm
from roost.config import Account
from roost.history import UNDO_DAYS
from roost.jobs import _ntfy, classify_account, default_opener, digest_due, run_alerts, run_digest
from roost.vault import Vault

log = logging.getLogger("roost.worker")
TICK = 30
IDLE_SECONDS = 9 * 60  # cada cuánto se renueva la espera IDLE (Gmail corta a los 29 minutos)
IDLE_MIN_GAP = 15  # segundos mínimos entre dos clasificaciones de la misma cuenta por IDLE


class IdleWatcher(threading.Thread):
    """Mantiene una conexión IDLE con la bandeja de entrada de una cuenta y llama a `on_new(id)`
    cuando llega correo. Si la conexión falla, reintenta con espera creciente (1 a 15 minutos)."""

    def __init__(self, account: Account, connect, on_new, seconds: int = IDLE_SECONDS, backoff: float = 60):
        super().__init__(daemon=True, name=f"idle-{account.id}")
        self.account, self.connect, self.on_new, self.seconds = account, connect, on_new, seconds
        self.backoff = backoff
        self._stop = threading.Event()
        self.unsupported = False

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        wait = self.backoff
        while not self._stop.is_set():
            try:
                with self.connect(self.account) as g:
                    if not g.supports_idle():
                        self.unsupported = True
                        log.info("%s: sin IMAP IDLE (hace falta Python 3.14+); solo clasificación periódica",
                                 self.account.id)
                        return
                    if not g.select("INBOX", readonly=True):
                        raise RuntimeError("no se pudo abrir INBOX")
                    wait = self.backoff
                    while not self._stop.is_set():
                        if g.wait_new_mail(self.seconds):
                            self.on_new(self.account.id)
            except Exception as e:  # noqa: BLE001 - se reintenta
                if self._stop.is_set():
                    return
                log.warning("%s: IDLE: %s; reintento en %d s", self.account.id, e, wait)
                self._stop.wait(wait)
                wait = min(wait * 2, 900)


class Worker:
    def __init__(self, load_settings, opener_factory=None, notify=None):
        """`opener_factory(vault, timeout)` y `notify(s, vault, título, texto)` se sustituyen en las pruebas."""
        self.load_settings = load_settings
        self.opener_factory = opener_factory or (lambda vault, timeout=60: default_opener(vault, timeout))
        self.notify = notify or (lambda s, vault, title, body: _ntfy(s, vault, title, body, ["warning"]))
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.last = {"classify": -1e9, "alerts": -1e9, "digest": -1e9, "daily": -1e9}
        self.last_account: dict[str, float] = {}
        self.due: set[str] = set()
        self.lock = threading.Lock()
        self.watchers: dict[str, IdleWatcher] = {}
        self._no_idle = False  # este Python no tiene IMAP IDLE

    # ----- IDLE -----

    def new_mail(self, account_id: str) -> None:
        with self.lock:
            self.due.add(account_id)
        self.wake.set()

    def sync_watchers(self, s) -> None:
        """Un IdleWatcher por cuenta mientras general.idle esté activado; se paran los que sobran."""
        want = {a.id: a for a in s.accounts} if s.idle else {}
        for aid, w in list(self.watchers.items()):
            if aid not in want or w.account != want[aid] or not w.is_alive():
                w.stop()
                del self.watchers[aid]
        for aid, acc in want.items():
            if aid not in self.watchers and not self._no_idle:
                cfg = s.config_dir

                def connect(a, cfg=cfg):  # la contraseña se lee al conectar: vale si cambia
                    return self.opener_factory(Vault(cfg), IDLE_SECONDS + 120)(a)

                w = IdleWatcher(acc, connect, self.new_mail)
                w.start()
                self.watchers[aid] = w
        if any(w.unsupported for w in self.watchers.values()):
            self._no_idle = True  # este Python no tiene IDLE: no se vuelve a intentar

    # ----- una vuelta -----

    def classify(self, s, db, opener, vault, accounts) -> None:
        for a in accounts:
            self.last_account[a.id] = time.monotonic()
            try:
                rep = classify_account(s, a, db, opener, s.apply)
            except Exception as e:  # noqa: BLE001 - una cuenta no para las demás
                log.error("%s: error al clasificar: %s", a.id, e)
                fails = health.account_failed(db, a.id, str(e))
                if s.alerts_errors_after and fails == s.alerts_errors_after:
                    self._tell(s, vault, f"Roost: {a.id} falla",
                               f"No se ha podido clasificar {fails} veces seguidas.\n{str(e)[:300]}")
            else:
                if n := sum(rep.by_label.values()):
                    log.info("%s: %d vistos, %d clasificados%s", a.id, rep.seen, n, "" if s.apply else " (simulación)")
                before = health.account_ok(db, a.id)
                if s.alerts_errors_after and before >= s.alerts_errors_after:
                    self._tell(s, vault, f"Roost: {a.id} vuelve a funcionar", "Ya se puede clasificar de nuevo.")
            health.beat(db)

    def _tell(self, s, vault, title: str, body: str) -> None:
        if not vault.get("ntfy.topic"):
            return
        try:
            self.notify(s, vault, title, body)
        except Exception as e:  # noqa: BLE001
            log.warning("No se pudo avisar por ntfy: %s", e)

    def daily(self, s, db) -> None:
        """Una vez al día: borrar lo viejo de data/roost.db y la copia de seguridad."""
        today = datetime.now(timezone.utc).astimezone(s.tz).date().isoformat()
        if dbm.get_meta(db, "purge.last_date") != today:
            n = dbm.purge(db, s.keep_days, UNDO_DAYS)
            dbm.set_meta(db, "purge.last_date", today)
            db.commit()
            if sum(n.values()):
                log.info("Limpieza de data/roost.db: %s", ", ".join(f"{k} {v}" for k, v in n.items() if v))
        if s.backup_enabled and backup.due(s, dbm.get_meta(db, "backup.last_date")):
            try:
                path = backup.make(s)
                backup.prune(path.parent, s.backup_keep)
                log.info("Copia de seguridad: %s", path.name)
            except Exception as e:  # noqa: BLE001
                log.error("Copia de seguridad: %s", e)
            dbm.set_meta(db, "backup.last_date", today)  # también si falla: se reintenta mañana, sin repetir cada 10 min
            db.commit()

    def tick(self) -> None:
        s = self.load_settings()
        vault = Vault(s.config_dir)
        opener = self.opener_factory(vault)
        db = dbm.connect(s.db_path)
        try:
            health.beat(db)
            self.sync_watchers(s)
            now = time.monotonic()
            with self.lock:
                due, self.due = self.due, set()
            if now - self.last["classify"] >= s.classify_every_minutes * 60:
                self.last["classify"] = now
                self.classify(s, db, opener, vault, s.accounts)
            elif due:
                ready = [a for a in s.accounts if a.id in due
                         and now - self.last_account.get(a.id, -1e9) >= IDLE_MIN_GAP]
                with self.lock:  # las que se clasificaron hace muy poco, en la próxima vuelta
                    self.due |= due - {a.id for a in ready}
                self.classify(s, db, opener, vault, ready)
            if s.alerts_enabled and now - self.last["alerts"] >= s.alerts_every_minutes * 60:
                self.last["alerts"] = now
                try:
                    n = run_alerts(s, vault, db, opener)
                    if n:
                        log.info("Alertas enviadas: %d", n)
                except Exception as e:  # noqa: BLE001
                    log.error("Error en alertas: %s", e)
            if s.digest_enabled and now - self.last["digest"] >= 600 and digest_due(s, db):
                self.last["digest"] = now
                try:
                    run_digest(s, vault, db)
                    log.info("Resumen diario enviado")
                except Exception as e:  # noqa: BLE001
                    log.error("Error en el resumen diario: %s", e)
            if now - self.last["daily"] >= 600:
                self.last["daily"] = now
                self.daily(s, db)
        finally:
            db.close()

    def run(self) -> int:
        log.info("Worker iniciado")
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001
                log.error("Error de configuración: %s", e)
            self.wake.wait(TICK)
            self.wake.clear()
        for w in self.watchers.values():
            w.stop()
        log.info("Worker detenido")
        return 0

    def shutdown(self, *_) -> None:
        self.stop.set()
        self.wake.set()


def run_forever(load_settings) -> int:
    w = Worker(load_settings)
    signal.signal(signal.SIGTERM, w.shutdown)
    signal.signal(signal.SIGINT, w.shutdown)
    return w.run()
