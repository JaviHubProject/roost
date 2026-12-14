"""Base de datos local (data/roost.db).

Guarda, por correo clasificado: id de Gmail, cuenta, fecha, remitente, etiqueta
y si se aplicó. NO guarda asuntos ni cuerpos: el panel lee los asuntos en vivo.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    account     TEXT NOT NULL,
    msgid       TEXT NOT NULL,
    date        TEXT NOT NULL,       -- ISO 8601 en UTC
    sender      TEXT NOT NULL,
    label       TEXT NOT NULL,
    rule_source TEXT NOT NULL,       -- manual | learned | fallback
    applied     INTEGER NOT NULL,    -- 1 si se etiquetó en Gmail, 0 si fue simulación
    PRIMARY KEY (account, msgid)
);
CREATE INDEX IF NOT EXISTS messages_date ON messages(date);
CREATE TABLE IF NOT EXISTS alerts_sent (
    account TEXT NOT NULL,
    msgid   TEXT NOT NULL,
    sent_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (account, msgid)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    db = sqlite3.connect(path, timeout=60)
    if new:
        os.chmod(path, 0o600)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    return db


def record(db, account, msgid, date, sender, label, rule_source, applied) -> None:
    db.execute(
        """INSERT INTO messages VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(account, msgid) DO UPDATE SET
             label=excluded.label, rule_source=excluded.rule_source,
             applied=MAX(messages.applied, excluded.applied)""",
        (account, msgid, date, sender, label, rule_source, int(applied)))


def is_applied(db, account, msgid) -> bool:
    row = db.execute("SELECT applied FROM messages WHERE account=? AND msgid=?",
                     (account, msgid)).fetchone()
    return bool(row and row[0])


def get_meta(db, key, default=None):
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(db, key, value) -> None:
    db.execute("INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, str(value)))
