"""Cambios en Gmail pedidos desde el panel, hechos en segundo plano.

Al clasificar un correo de «Por revisar» o mover varios de etiqueta (y crear su regla), la
página no espera a Gmail: el panel acepta la petición, responde al momento con el id de la tarea
y app.js pregunta por ella hasta que termina, mientras la persona sigue con otros correos.

Una cola por cuenta, con un solo hilo cada una: las tareas de una cuenta se hacen de una en una
y en orden (una conexión cada vez), y las de cuentas distintas no se esperan entre sí. El estado
vive en memoria: se pierde al reiniciar el panel.
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

log = logging.getLogger("roost.web")

MAX_KEEP = 200  # tareas terminadas que se recuerdan (para que app.js lea su resultado)


class TareaError(Exception):
    """Fallo con un mensaje que se puede enseñar tal cual."""


@dataclass
class Tarea:
    id: str
    account: str
    state: str = "pendiente"  # pendiente | en curso | hecho | error
    message: str = ""
    created: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def finished(self) -> bool:
        return self.state in ("hecho", "error")


class Tareas:
    def __init__(self):
        self._lock = threading.Lock()
        self._tasks: dict[str, Tarea] = {}
        self._queues: dict[str, deque] = {}
        self._running: set[str] = set()  # cuentas con su hilo en marcha

    def add(self, account: str, work: Callable[[], str], failed: str) -> Tarea:
        """Pone `work` en la cola de la cuenta. `work()` devuelve el mensaje para la persona; si
        lanza TareaError se enseña su texto y, con cualquier otra excepción, `failed`."""
        task = Tarea(secrets.token_urlsafe(12), account)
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
            return self._tasks.get(task_id)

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
