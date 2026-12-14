"""Bucle de tareas programadas: clasificar, alertas y resumen diario.

Recarga la configuración en cada vuelta, así los cambios en config/ se aplican
sin reiniciar. Los errores de una cuenta no paran las demás.
"""

from __future__ import annotations

import logging
import signal
import threading
import time

from roost import db as dbm
from roost.jobs import classify_account, default_opener, digest_due, run_alerts, run_digest
from roost.vault import Vault

log = logging.getLogger("roost.worker")
TICK = 30


def run_forever(load_settings) -> int:
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *a: stop.set())
    signal.signal(signal.SIGINT, lambda *a: stop.set())
    last = {"classify": -1e9, "alerts": -1e9, "digest": -1e9}
    log.info("Worker iniciado")
    while not stop.is_set():
        try:
            s = load_settings()
            vault = Vault(s.config_dir)
            opener = default_opener(vault)
            db = dbm.connect(s.db_path)
            now = time.monotonic()
            if now - last["classify"] >= s.classify_every_minutes * 60:
                last["classify"] = now
                for a in s.accounts:
                    try:
                        rep = classify_account(s, a, db, opener, s.apply)
                        log.info("%s: %d vistos, %d clasificados%s", a.id, rep.seen,
                                 sum(rep.by_label.values()), "" if s.apply else " (simulación)")
                    except Exception as e:
                        log.error("%s: error al clasificar: %s", a.id, e)
            if s.alerts_enabled and now - last["alerts"] >= s.alerts_every_minutes * 60:
                last["alerts"] = now
                try:
                    n = run_alerts(s, vault, db, opener)
                    if n:
                        log.info("Alertas enviadas: %d", n)
                except Exception as e:
                    log.error("Error en alertas: %s", e)
            if s.digest_enabled and now - last["digest"] >= 600 and digest_due(s, db):
                last["digest"] = now
                try:
                    run_digest(s, vault, db)
                    log.info("Resumen diario enviado")
                except Exception as e:
                    log.error("Error en el resumen diario: %s", e)
            db.close()
        except Exception as e:
            log.error("Error de configuración: %s", e)
        stop.wait(TICK)
    log.info("Worker detenido")
    return 0
