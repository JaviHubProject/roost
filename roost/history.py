"""Historial de los cambios hechos desde el panel, y deshacerlos.

Cada cambio en masa (Herramientas), cada correo clasificado en «Por revisar», cada cambio de
etiqueta de una lista y cada regla aplicada a correos anteriores queda en data/roost.db: cuándo,
en qué cuenta, qué se hizo y a qué correos (su X-GM-MSGID). No se guardan asuntos ni cuerpos; al
mandar a la Papelera se guardan también las etiquetas que tenía cada correo, para devolvérselas.

Deshacer hace lo contrario en Gmail, durante UNDO_DAYS días (lo que Gmail guarda la Papelera):
- Papelera: saca los correos de la Papelera y les devuelve sus etiquetas (y la bandeja de entrada).
- Archivar: los vuelve a poner en la bandeja de entrada.
- Marcar como leídos: los vuelve a marcar como no leídos (solo los que no lo estaban).
- Poner o quitar etiqueta, mover, clasificar a mano y reglas aplicadas a anteriores: les quita la
  etiqueta que se puso y les devuelve la que se quitó. La regla creada, si la hubo, se queda.
Los correos que ya no están (borrados para siempre, o la Papelera vaciada) se saltan.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from roost.db import utcnow_iso

UNDO_DAYS = 30
INBOX = "\\Inbox"

KINDS = {
    "trash": "A la Papelera",
    "archive": "Archivados",
    "read": "Marcados como leídos",
    "label": "Etiqueta puesta",
    "unlabel": "Etiqueta quitada",
    "move": "Cambio de etiqueta",
    "review": "Clasificado a mano",
    "backfill": "Regla en correos anteriores",
}


class UndoError(Exception):
    """No se pudo deshacer. El mensaje se puede enseñar tal cual."""


@dataclass
class Action:
    id: int
    created: datetime
    account: str
    kind: str
    summary: str
    added: str
    removed: str
    count: int
    undone: datetime | None = None

    def undoable(self, now: datetime | None = None) -> bool:
        now = now or datetime.now(timezone.utc)
        return self.undone is None and self.kind in KINDS and now - self.created < timedelta(days=UNDO_DAYS)


def _dt(v: str | None) -> datetime | None:
    return datetime.fromisoformat(v) if v else None


def _action(row) -> Action:
    return Action(row[0], _dt(row[1]), row[2], row[3], row[4], row[5], row[6], row[7], _dt(row[8]))


_COLS = "id, created, account, kind, summary, added, removed, count, undone"


def record(db, account: str, kind: str, summary: str, items, added: str = "", removed: str = "",
           now: datetime | None = None) -> int | None:
    """Apunta un cambio. `items`: [(X-GM-MSGID, etiquetas de antes o [])]. Sin correos no apunta nada."""
    items = [(msgid, labels) for msgid, labels in items if msgid]
    if not items:
        return None
    cur = db.execute(f"INSERT INTO actions (created, account, kind, summary, added, removed, count) "
                     f"VALUES (?,?,?,?,?,?,?)", (utcnow_iso(now), account, kind, summary[:500], added, removed,
                                                 len(dict(items))))
    db.executemany("INSERT OR IGNORE INTO action_items VALUES (?,?,?)",
                   [(cur.lastrowid, msgid, json.dumps(labels, ensure_ascii=False) if labels else "")
                    for msgid, labels in items])
    db.commit()
    return cur.lastrowid


def actions(db, limit: int = 200) -> list[Action]:
    """Los cambios, del más reciente al más antiguo."""
    return [_action(r) for r in db.execute(f"SELECT {_COLS} FROM actions ORDER BY id DESC LIMIT ?", (limit,))]


def get(db, action_id: int) -> Action | None:
    row = db.execute(f"SELECT {_COLS} FROM actions WHERE id=?", (action_id,)).fetchone()
    return _action(row) if row else None


def items(db, action_id: int) -> list[tuple[str, list[str]]]:
    return [(msgid, json.loads(labels) if labels else [])
            for msgid, labels in db.execute("SELECT msgid, labels FROM action_items WHERE action_id=? ORDER BY msgid",
                                            (action_id,))]


def claim(db, action_id: int, now: datetime | None = None) -> bool:
    """Lo marca como deshecho antes de empezar, para que dos clics no lo deshagan dos veces.
    False si ya estaba deshecho (o deshaciéndose)."""
    n = db.execute("UPDATE actions SET undone=? WHERE id=? AND undone IS NULL", (utcnow_iso(now), action_id)).rowcount
    db.commit()
    return n == 1


def release(db, action_id: int) -> None:
    """Si deshacer falla, se puede volver a intentar."""
    db.execute("UPDATE actions SET undone=NULL WHERE id=?", (action_id,))
    db.commit()


def labels_before(m) -> list[str]:
    """Lo que se apunta de un correo antes de mandarlo a la Papelera: sus etiquetas y si estaba en Recibidos."""
    return [lab for lab in m.labels if lab == INBOX or not lab.startswith("\\")]


# ---------- Deshacer en Gmail ----------

def _locate(g, msgids) -> list[tuple[bytes, str]]:
    """(UID en la carpeta abierta, X-GM-MSGID) de los que siguen ahí."""
    out = []
    for msgid in msgids:
        uids = g.search("X-GM-MSGID", msgid)
        if uids:
            out.append((uids[0], msgid))
    return out


def undo(g, action: Action, its: list[tuple[str, list[str]]]) -> int:
    """Deshace `action` con la conexión `g` abierta. Devuelve cuántos correos se han restaurado."""
    if action.kind == "trash":
        return _untrash(g, its)
    if not g.select_all_mail(readonly=False):
        raise UndoError("«Todos» no está visible por IMAP en esta cuenta (ajustes de Gmail, «Etiquetas»).")
    found = _locate(g, [msgid for msgid, _ in its])
    if not found:
        return 0
    uids = [uid for uid, _ in found]
    if action.kind == "read":
        g.unflag_many(uids, "\\Seen")
        return len(found)
    add, remove = action.removed, action.added  # al revés que el cambio (archivar quitó "\\Inbox")
    g.change_labels(uids, add=add, remove=remove)
    if remove and not remove.startswith("\\"):
        _check_removed(g, found, remove, add)
    return len(found)


def _check_removed(g, found, remove: str, kept: str) -> None:
    """Gmail a veces responde OK a -X-GM-LABELS y no quita la etiqueta: se comprueba y se quita por la
    carpeta, solo si el correo sigue en otra carpeta visible (la que se devuelve o Recibidos)."""
    visible = set(g.list_labels())
    for uid, msgid in found:
        now = g.labels_of(uid)
        if remove in now and ((kept and (kept in visible or kept == INBOX)) or INBOX in now):
            g.drop_from_label(remove, msgid)


def _untrash(g, its: list[tuple[str, list[str]]]) -> int:
    """Saca los correos de la Papelera a su sitio (Recibidos si estaban ahí; si no, su primera
    etiqueta; sin ninguna, Recibidos) y les devuelve el resto de sus etiquetas."""
    trash = g.special_folder("\\Trash")
    if not trash:
        raise UndoError("La Papelera no está visible por IMAP (ajustes de Gmail, «Etiquetas»).")
    if not g.select(trash, readonly=False):
        raise UndoError("No se pudo abrir la Papelera.")
    labels = dict(its)
    back = []
    for uid, msgid in _locate(g, [msgid for msgid, _ in its]):
        before = labels.get(msgid, [])
        own = [lab for lab in before if lab != INBOX]
        target = "INBOX" if INBOX in before or not own else own[0]
        if target != "INBOX":
            g.ensure_label(target)
        g.move_to([uid], target)
        back.append((msgid, [lab for lab in own if lab != target]))
    if any(rest for _, rest in back) and g.select_all_mail(readonly=False):
        for msgid, rest in back:
            uids = g.search("X-GM-MSGID", msgid)
            for lab in rest if uids else []:
                g.change_labels(uids[:1], add=lab)
    return len(back)


def summary_text(kind: str, detail: str = "") -> str:
    base = KINDS.get(kind, kind)
    return f"{base}: {detail}" if detail else base
