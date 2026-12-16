"""Cambios en Gmail pedidos desde el panel, hechos en segundo plano.

Al clasificar un correo de «Por revisar» o mover varios de etiqueta (y crear su regla), la
página no espera a Gmail: el panel acepta la petición, responde al momento con el id de la tarea
y app.js pregunta por ella hasta que termina, mientras la persona sigue con otros correos.

Una cola por cuenta, con un solo hilo cada una: las tareas de una cuenta se hacen de una en una
y en orden (una conexión cada vez), y las de cuentas distintas no se esperan entre sí. El estado
vive en memoria y, si se da `db_path`, también en data/roost.db (tabla tasks): tras un reinicio
del panel se sigue sabiendo cómo terminó cada una, y las que estaban a medias quedan como
interrumpidas (no se repiten solas: podría haber cambiado el buzón).
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from roost import db as dbm

log = logging.getLogger("roost.web")

MAX_KEEP = 200  # tareas terminadas que se recuerdan en memoria (para que app.js lea su resultado)
INTERRUPTED = "Se interrumpió al reiniciarse el panel. Mira el historial y repítelo si hace falta."


class TareaError(Exception):
    """Fallo con un mensaje que se puede enseñar tal cual."""


@dataclass
class Tarea:
    id: str
    account: str
    state: str = "pendiente"  # pendiente | en curso | hecho | error
    message: str = ""
    created: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    what: str = ""  # qué es, en palabras (para el historial si se interrumpe)

    @property
    def finished(self) -> bool:
        return self.state in ("hecho", "error")


class Tareas:
    def __init__(self, db_path: Callable | None = None):
        """`db_path()`: ruta de data/roost.db donde se guarda el estado (None = solo en memoria)."""
        self._lock = threading.Lock()
        self._tasks: dict[str, Tarea] = {}
        self._queues: dict[str, deque] = {}
        self._running: set[str] = set()  # cuentas con su hilo en marcha
        self._db_path = db_path
        self._recover()

    # ----- data/roost.db -----

    def _connect(self):
        return dbm.connect(self._db_path()) if self._db_path else None

    def _recover(self) -> None:
        """Al arrancar, las que no terminaron se marcan como interrumpidas."""
        try:
            db = self._connect()
            if db is None:
                return
            try:
                db.execute("UPDATE tasks SET state='error', message=?, finished=? "
                           "WHERE state IN ('pendiente', 'en curso')", (INTERRUPTED, dbm.utcnow_iso()))
                db.commit()
            finally:
                db.close()
        except Exception as ex:  # noqa: BLE001 - sin base de datos, el panel sigue
            log.warning("Tareas: no se pudo leer data/roost.db: %s", ex)

    def _save(self, task: Tarea) -> None:
        try:
            db = self._connect()
            if db is None:
                return
            try:
                db.execute("INSERT INTO tasks (id, account, what, state, message, created, finished) "
                           "VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state, "
                           "message=excluded.message, finished=excluded.finished",
                           (task.id, task.account, task.what, task.state, task.message,
                            dbm.utcnow_iso(task.created), dbm.utcnow_iso() if task.finished else None))
                db.commit()
            finally:
                db.close()
        except Exception as ex:  # noqa: BLE001
            log.warning("Tareas: no se pudo guardar el estado: %s", ex)

    def recent(self, limit: int = 20, days: int = 30) -> list[Tarea]:
        """Las últimas tareas con nombre (`what`), de la más nueva a la más antigua, para el historial:
        cómo terminaron, también las que se cortaron al reiniciarse el panel."""
        with self._lock:
            mem = [t for t in self._tasks.values() if t.what]
        try:
            db = self._connect()
            if db is None:
                return sorted(mem, key=lambda t: t.created, reverse=True)[:limit]
            try:
                rows = db.execute("SELECT id, account, state, message, created, what FROM tasks "
                                  "WHERE what != '' AND created >= ? ORDER BY created DESC, rowid DESC LIMIT ?",
                                  (dbm.utcnow_iso(datetime.now(timezone.utc) - timedelta(days=days)), limit)).fetchall()
            finally:
                db.close()
        except Exception:  # noqa: BLE001
            return sorted(mem, key=lambda t: t.created, reverse=True)[:limit]
        live = {t.id: t for t in mem}  # en memoria está más al día
        return [live.get(i) or Tarea(i, a, st, msg, datetime.fromisoformat(c), what)
                for i, a, st, msg, c, what in rows]

    def add(self, account: str, work: Callable[[], str], failed: str, what: str = "") -> Tarea:
        """Pone `work` en la cola de la cuenta. `work()` devuelve el mensaje para la persona; si
        lanza TareaError se enseña su texto y, con cualquier otra excepción, `failed`."""
        task = Tarea(secrets.token_urlsafe(12), account, what=what)
        self._save(task)
        with self._lock:
            self._tasks[task.id] = task
            self._trim()
            self._queues.setdefault(account, deque()).append((task, work, failed))
            if account not in self._running:
                self._running.add(account)
                threading.Thread(target=self._worker, args=(account,), daemon=True).start()
        return task

    def busy(self, account: str) -> bool:
        """Si esa cuenta tiene alguna tarea pendiente o en curso."""
        with self._lock:
            return account in self._running

    def get(self, task_id: str) -> Tarea | None:
        with self._lock:
            task = self._tasks.get(task_id)
        if task is not None or not task_id:
            return task
        try:  # de antes de un reinicio, o ya olvidada en memoria
            db = self._connect()
            if db is None:
                return None
            try:
                row = db.execute("SELECT id, account, state, message, created, what FROM tasks WHERE id=?",
                                 (task_id,)).fetchone()
            finally:
                db.close()
        except Exception:  # noqa: BLE001
            return None
        return Tarea(row[0], row[1], row[2], row[3], datetime.fromisoformat(row[4]), row[5]) if row else None

    def wait(self, timeout: float = 10) -> None:
        """Espera a que no quede nada por hacer (para las pruebas)."""
        for _ in range(int(timeout / 0.01)):
            with self._lock:
                if not self._running:
                    return
            time.sleep(0.01)

    def _trim(self) -> None:
        done = [t for t in self._tasks.values() if t.finished]
        for old in sorted(done, key=lambda t: t.created)[:-MAX_KEEP]:
            del self._tasks[old.id]

    def _worker(self, account: str) -> None:
        while True:
            with self._lock:
                q = self._queues.get(account)
                if not q:  # sin trabajo: el hilo termina y el siguiente add lanza otro
                    self._running.discard(account)
                    self._queues.pop(account, None)
                    return
                task, work, failed = q.popleft()
                task.state = "en curso"
            self._save(task)
            try:
                message, state = work(), "hecho"
            except Exception as ex:  # noqa: BLE001 - se enseña en el panel
                if isinstance(ex, TareaError):
                    message = str(ex)
                else:
                    log.error("Tarea en %s: %s", account, ex)
                    message = failed
                state = "error"
            with self._lock:
                task.message, task.state = message, state
            self._save(task)
