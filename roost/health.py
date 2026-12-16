"""Señales del worker en data/roost.db (tabla meta), para saber si está vivo y si alguna cuenta falla.

- worker.heartbeat: cuándo dio su última vuelta (cada TICK segundos). Lo mira `roost health`, que
  usa el healthcheck del contenedor worker, y el panel.
- worker.ok.<cuenta>: cuándo la clasificó bien por última vez.
- worker.error.<cuenta> y worker.fails.<cuenta>: su último error y cuántas veces seguidas ha fallado.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from roost import db as dbm

HEARTBEAT = "worker.heartbeat"
MAX_AGE = 900  # segundos sin señales a partir de los que el worker se da por caído


@dataclass
class AccountHealth:
    ok: datetime | None = None
    error: str = ""
    error_at: datetime | None = None
    fails: int = 0


@dataclass
class WorkerHealth:
    heartbeat: datetime | None = None
    accounts: dict[str, AccountHealth] = field(default_factory=dict)

    def age(self, now: datetime | None = None) -> float | None:
        if self.heartbeat is None:
            return None
        return ((now or datetime.now(timezone.utc)) - self.heartbeat).total_seconds()

    def alive(self, max_age: float = MAX_AGE, now: datetime | None = None) -> bool:
        age = self.age(now)
        return age is not None and age <= max_age


def beat(db, now: datetime | None = None) -> None:
    dbm.set_meta(db, HEARTBEAT, dbm.utcnow_iso(now))
    db.commit()


def account_ok(db, account_id: str, now: datetime | None = None) -> int:
    """Apunta que la cuenta ha ido bien. Devuelve cuántas veces seguidas había fallado antes."""
    before = int(dbm.get_meta(db, f"worker.fails.{account_id}", "0") or 0)
    dbm.set_meta(db, f"worker.ok.{account_id}", dbm.utcnow_iso(now))
    dbm.set_meta(db, f"worker.fails.{account_id}", "0")
    db.execute("DELETE FROM meta WHERE key=?", (f"worker.error.{account_id}",))
    db.commit()
    return before


def account_failed(db, account_id: str, error: str, now: datetime | None = None) -> int:
    """Apunta el fallo. Devuelve cuántas veces seguidas ha fallado ya (contando esta)."""
    fails = int(dbm.get_meta(db, f"worker.fails.{account_id}", "0") or 0) + 1
    dbm.set_meta(db, f"worker.fails.{account_id}", str(fails))
    dbm.set_meta(db, f"worker.error.{account_id}", f"{dbm.utcnow_iso(now)} {error[:300]}")
    db.commit()
    return fails


def read(db, account_ids) -> WorkerHealth:
    h = WorkerHealth()
    if v := dbm.get_meta(db, HEARTBEAT):
        h.heartbeat = datetime.fromisoformat(v)
    for aid in account_ids:
        a = AccountHealth()
        if v := dbm.get_meta(db, f"worker.ok.{aid}"):
            a.ok = datetime.fromisoformat(v)
        if v := dbm.get_meta(db, f"worker.error.{aid}"):
            when, _, a.error = v.partition(" ")
            a.error_at = datetime.fromisoformat(when)
        a.fails = int(dbm.get_meta(db, f"worker.fails.{aid}", "0") or 0)
        h.accounts[aid] = a
    return h
