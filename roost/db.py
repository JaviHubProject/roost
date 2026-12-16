"""Base de datos local (data/roost.db).

Guarda, por correo clasificado: id de Gmail, cuenta, fecha, remitente, etiqueta
y si se aplicó. NO guarda asuntos ni cuerpos: el panel lee los asuntos en vivo.

También el historial de cambios hechos desde el panel (para poder deshacerlos: ver
roost/history.py), el estado de las tareas en segundo plano y las señales del worker
(tabla meta). Los datos viejos se borran con `purge` (el worker lo hace una vez al día).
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
-- Cambios hechos desde el panel (Herramientas, Por revisar, mover, reglas aplicadas a anteriores).
CREATE TABLE IF NOT EXISTS actions (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    created  TEXT NOT NULL,              -- ISO 8601 en UTC
    account  TEXT NOT NULL,
    kind     TEXT NOT NULL,              -- trash | archive | read | label | unlabel | move | review | backfill
    summary  TEXT NOT NULL,              -- qué se hizo, en palabras (sin asuntos)
    added    TEXT NOT NULL DEFAULT '',   -- etiqueta que se puso ("\\Inbox" = bandeja de entrada)
    removed  TEXT NOT NULL DEFAULT '',   -- etiqueta que se quitó
    count    INTEGER NOT NULL,
    undone   TEXT                        -- cuándo se deshizo (o se está deshaciendo)
);
CREATE INDEX IF NOT EXISTS actions_created ON actions(created);
CREATE TABLE IF NOT EXISTS action_items (
    action_id INTEGER NOT NULL,
    msgid     TEXT NOT NULL,             -- X-GM-MSGID
    labels    TEXT NOT NULL DEFAULT '',  -- JSON con sus etiquetas de antes (solo al mandar a la Papelera)
    PRIMARY KEY (action_id, msgid)
);
-- Tareas en segundo plano del panel: su resultado sobrevive a un reinicio.
CREATE TABLE IF NOT EXISTS tasks (
    id       TEXT PRIMARY KEY,
    account  TEXT NOT NULL,
    what     TEXT NOT NULL DEFAULT '',
    state    TEXT NOT NULL,              -- pendiente | en curso | hecho | error
    message  TEXT NOT NULL DEFAULT '',
    created  TEXT NOT NULL,
    finished TEXT
);
-- Reglas aplicadas a correos anteriores: las pendientes siguen tras un reinicio del panel.
CREATE TABLE IF NOT EXISTS backfill_jobs (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    account  TEXT NOT NULL,
    sender   TEXT NOT NULL,
    label    TEXT NOT NULL,
    remove   TEXT NOT NULL DEFAULT '',
    state    TEXT NOT NULL,
    changed  INTEGER NOT NULL DEFAULT 0,
    error    TEXT NOT NULL DEFAULT '',
    created  TEXT NOT NULL,
    finished TEXT
);
"""

ALERTS_KEEP_DAYS = 30  # las alertas solo miran el último día: basta con recordar un mes
TASKS_KEEP_DAYS = 30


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


def utcnow_iso(now=None) -> str:
    from datetime import datetime, timezone
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")


def purge(db, keep_days: int, undo_days: int, now=None) -> dict:
    """Borra lo viejo: correos clasificados y cambios del historial de más de `keep_days` días,
    los correos de cada cambio pasados `undo_days` (ya no se puede deshacer), alertas enviadas
    de más de ALERTS_KEEP_DAYS y tareas terminadas de más de TASKS_KEEP_DAYS. Devuelve cuántas
    filas se borraron de cada tabla."""
    from datetime import datetime, timedelta, timezone
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    def before(days: int) -> str:
        return (now - timedelta(days=days)).isoformat(timespec="seconds")

    out = {}
    out["messages"] = db.execute("DELETE FROM messages WHERE date < ?", (before(keep_days),)).rowcount
    out["action_items"] = db.execute(
        "DELETE FROM action_items WHERE action_id IN (SELECT id FROM actions WHERE created < ?)",
        (before(min(undo_days, keep_days)),)).rowcount
    out["actions"] = db.execute("DELETE FROM actions WHERE created < ?", (before(keep_days),)).rowcount
    out["alerts_sent"] = db.execute("DELETE FROM alerts_sent WHERE sent_at < ?",
                                    (before(ALERTS_KEEP_DAYS).replace("T", " ")[:19],)).rowcount
    out["tasks"] = db.execute("DELETE FROM tasks WHERE finished IS NOT NULL AND finished < ?",
                              (before(TASKS_KEEP_DAYS),)).rowcount
    out["backfill_jobs"] = db.execute("DELETE FROM backfill_jobs WHERE finished IS NOT NULL AND finished < ?",
                                      (before(TASKS_KEEP_DAYS),)).rowcount
    db.commit()
    return out
