"""Aplicar una regla de remitente a sus correos anteriores, en segundo plano.

Lo usa el panel cuando, al crear una regla («Crear regla para este remitente»), se marca
«Aplicar también a sus correos anteriores». Busca en «Todos» los correos de esa dirección
exacta, les pone la etiqueta de la regla y les quita la etiqueta de la que venían (por ejemplo
«Por revisar»). Se hace desde «Todos» porque Gmail no quita por IMAP la etiqueta de la carpeta
abierta.

Una sola cola con un solo hilo: las tareas se hacen de una en una, con una conexión cada vez, para
no abrir muchas conexiones a la misma cuenta. El estado se ve en la página «Reglas» y, si se da
`db_path`, se guarda en data/roost.db (tabla backfill_jobs): las tareas pendientes o a medias de
antes de un reinicio se vuelven a encolar (ver App.resume) y se pueden repetir sin problema,
porque solo tocan los correos que aún no tienen la etiqueta.
"""

from __future__ import annotations

import logging
import queue
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from roost import db as dbm

log = logging.getLogger("roost.web")

# Lo que se acepta como dirección en la búsqueda de Gmail: sin comillas, espacios ni paréntesis.
_ADDRESS = re.compile(r"^[^\s\"'()\\]+@[^\s\"'()\\]+$")
MAX_KEEP = 20  # tareas terminadas que se recuerdan para enseñarlas


@dataclass
class Backfill:
    account: str
    sender: str
    label: str
    remove: str = ""  # etiqueta que se quita (de la que venía el correo); "" = ninguna
    state: str = "pendiente"  # pendiente | en curso | hecho | error
    found: int = 0
    changed: int = 0
    error: str = ""
    created: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    finished: datetime | None = None
    id: int | None = None  # fila en data/roost.db
    changes: list = field(default_factory=list)  # [(X-GM-MSGID, [])] de los cambiados, para el historial


def valid_sender(sender: str) -> bool:
    return bool(_ADDRESS.match(sender or ""))


def run(job: Backfill, g) -> None:
    """Hace la tarea con la conexión `g` ya abierta. Rellena found/changed."""
    if not g.select_all_mail(readonly=False):
        raise RuntimeError("no se pudo abrir «Todos» en Gmail")
    uids = g.search("X-GM-RAW", f'"from:{job.sender}"')
    # from: de Gmail también encuentra direcciones parecidas: solo los de esa dirección exacta,
    # y solo los que no tienen ya la etiqueta (o aún tienen la que se quita).
    mine = [m for m in g.fetch(uids) if m.sender == job.sender
            and (job.label not in m.labels or (job.remove and job.remove in m.labels))]
    job.found = len(mine)
    job.changes = [(m.msgid, []) for m in mine if m.msgid]
    if mine:
        g.relabel_many([m.uid.encode() for m in mine], job.label, job.remove)
        if job.remove:
            # Gmail a veces responde OK a -X-GM-LABELS sin quitarla: se comprueba y se quita por la carpeta
            # (solo si el correo sigue en otra carpeta visible: la etiqueta nueva o Recibidos).
            visible = set(g.list_labels())
            for m in g.fetch([m.uid.encode() for m in mine]):
                if job.remove in m.labels and (job.label in visible or "\\Inbox" in m.labels):
                    g.drop_from_label(job.remove, m.msgid)
    job.changed = len(mine)


class BackfillQueue:
    def __init__(self, on_done: Callable[[Backfill], None] | None = None, db_path: Callable | None = None):
        self._q: queue.Queue = queue.Queue()
        self._jobs: list[Backfill] = []
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.on_done = on_done
        self._db_path = db_path
        self._load()

    # ----- data/roost.db -----

    def _connect(self):
        return dbm.connect(self._db_path()) if self._db_path else None

    def _load(self) -> None:
        """Las últimas terminadas, para enseñarlas en «Reglas» también tras un reinicio."""
        try:
            db = self._connect()
            if db is None:
                return
            try:
                rows = db.execute("SELECT id, account, sender, label, remove, state, changed, error, created, finished "
                                  "FROM backfill_jobs WHERE state IN ('hecho', 'error') "
                                  "ORDER BY id DESC LIMIT ?", (MAX_KEEP,)).fetchall()
            finally:
                db.close()
        except Exception as ex:  # noqa: BLE001
            log.warning("Reglas en correos anteriores: no se pudo leer data/roost.db: %s", ex)
            return
        for i, acc, sender, label, remove, state, changed, error, created, finished in reversed(rows):
            self._jobs.append(Backfill(acc, sender, label, remove, state, changed, changed, error,
                                       datetime.fromisoformat(created),
                                       datetime.fromisoformat(finished) if finished else None, i))

    def pending(self) -> list[Backfill]:
        """Las que quedaron pendientes o a medias antes de un reinicio (para volver a encolarlas)."""
        try:
            db = self._connect()
            if db is None:
                return []
            try:
                rows = db.execute("SELECT id, account, sender, label, remove, created FROM backfill_jobs "
                                  "WHERE state IN ('pendiente', 'en curso') ORDER BY id").fetchall()
            finally:
                db.close()
        except Exception:  # noqa: BLE001
            return []
        return [Backfill(acc, sender, label, remove, created=datetime.fromisoformat(created), id=i)
                for i, acc, sender, label, remove, created in rows]

    def _save(self, job: Backfill) -> None:
        try:
            db = self._connect()
            if db is None:
                return
            try:
                if job.id is None:
                    job.id = db.execute(
                        "INSERT INTO backfill_jobs (account, sender, label, remove, state, created) "
                        "VALUES (?,?,?,?,?,?)", (job.account, job.sender, job.label, job.remove, job.state,
                                                 dbm.utcnow_iso(job.created))).lastrowid
                else:
                    db.execute("UPDATE backfill_jobs SET state=?, changed=?, error=?, finished=? WHERE id=?",
                               (job.state, job.changed, job.error,
                                dbm.utcnow_iso(job.finished) if job.finished else None, job.id))
                db.commit()
            finally:
                db.close()
        except Exception as ex:  # noqa: BLE001
            log.warning("Reglas en correos anteriores: no se pudo guardar el estado: %s", ex)

    def add(self, job: Backfill, opener) -> Backfill:
        """Pone la tarea en la cola. `opener()` abre la conexión de esa cuenta (`with opener() as g`)."""
        if not valid_sender(job.sender):
            raise ValueError("dirección de remitente no válida")
        self._save(job)
        with self._lock:
            self._jobs.append(job)
            done = [j for j in self._jobs if j.state in ("hecho", "error")]
            for old in done[:-MAX_KEEP]:
                self._jobs.remove(old)
            self._q.put((job, opener))
            if self._thread is None:  # el hilo solo se marca como terminado bajo este mismo cerrojo
                self._thread = threading.Thread(target=self._worker, daemon=True)
                self._thread.start()
        return job

    def busy(self, account: str) -> bool:
        """Si esa cuenta tiene alguna tarea pendiente o en curso."""
        with self._lock:
            return any(j.account == account and j.state in ("pendiente", "en curso") for j in self._jobs)

    def jobs(self) -> list[Backfill]:
        """Las tareas, de la más nueva a la más antigua."""
        with self._lock:
            return list(reversed(self._jobs))

    def wait(self, timeout: float = 10) -> None:
        """Espera a que la cola se vacíe (para las pruebas)."""
        done = threading.Event()
        threading.Thread(target=lambda: (self._q.join(), done.set()), daemon=True).start()
        done.wait(timeout)

    def _worker(self) -> None:
        while True:
            try:
                job, opener = self._q.get(timeout=60)
            except queue.Empty:
                with self._lock:  # sin trabajo: el hilo termina y el siguiente add lanza otro
                    if self._q.empty():
                        self._thread = None
                        return
                continue
            job.state, state = "en curso", "error"
            self._save(job)
            try:
                with opener() as g:
                    run(job, g)
                state = "hecho"
                log.info("Correos anteriores de %s en %s: %d a «%s»", job.sender, job.account, job.changed, job.label)
            except Exception as ex:  # noqa: BLE001 - se enseña en el panel
                job.error = "No se pudo completar en Gmail."
                log.error("Correos anteriores de %s en %s: %s", job.sender, job.account, ex)
            finally:
                job.finished = datetime.now(timezone.utc)
                if self.on_done:  # antes de marcarla terminada: quien mira busy() ya ve las cifras olvidadas
                    try:
                        self.on_done(job)
                    except Exception:  # noqa: BLE001
                        pass
                job.state = state
                self._save(job)
                self._q.task_done()
