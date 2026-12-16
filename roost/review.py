"""Clasificar a mano los correos que Roost dejó en «Por revisar» (fallback_label).

Lo usa el panel: la persona elige la etiqueta de un correo; se le pone en Gmail, se le quita
«Por revisar» y, si lo pide, se guarda una regla manual para su remitente, de modo que los
siguientes correos de esa dirección se clasifiquen solos.
"""

from __future__ import annotations

import os
import tomllib

from roost import db as dbm
from roost.classify import Rule, validate_label, validate_rule
from roost.config import Account, Settings, load_rules, manual_rules_path, toml_str
from roost.jobs import Opener, to_utc_iso
from roost.learn import is_learnable_label


class ReviewError(ValueError):
    """No se pudo clasificar. El mensaje se puede mostrar tal cual."""


def target_labels(s: Settings, labels: list[str]) -> list[str]:
    """Etiquetas que se pueden elegir: las tuyas de Gmail, sin las de sistema ni «Por revisar»."""
    return sorted({lab for lab in labels if is_learnable_label(lab, [s.fallback_label])}, key=str.lower)


MAX_MOVE = 100  # correos como mucho por envío (los que muestra una lista del panel)


def reclassify(s: Settings, account: Account, opener: Opener, db, uid: str, msgid: str, label: str):
    """Pone `label` al correo `uid` de «Por revisar» y le quita «Por revisar». Devuelve el mensaje.
    `msgid` (X-GM-MSGID que vio la página) evita tocar otro correo si los UID cambiaron."""
    if not s.fallback_label:
        raise ReviewError("No hay etiqueta «Por revisar» configurada (fallback_label).")
    return move(s, account, opener, db, [(uid, msgid)], s.fallback_label, label)[0]


def move(s: Settings, account: Account, opener: Opener, db, items: list[tuple[str, str]],
         from_label: str, label: str) -> list:
    """Cambia de etiqueta los correos `items` [(uid, msgid)] de `from_label`: les pone `label` y
    les quita `from_label`. Devuelve los mensajes. Antes de tocar nada comprueba que todos siguen
    en `from_label` y son los mismos que vio la página (msgid); si alguno no, no cambia ninguno."""
    if not items:
        raise ReviewError("Elige al menos un correo.")
    if len(items) > MAX_MOVE:
        raise ReviewError(f"Como mucho {MAX_MOVE} correos a la vez.")
    if any(not uid.isdigit() for uid, _ in items):
        raise ReviewError("Correo no válido.")
    try:
        validate_label(label)
        validate_label(from_label)
    except ValueError as ex:
        raise ReviewError(f"Etiqueta no válida: {ex}") from ex
    if not is_learnable_label(label, [s.fallback_label]) or label == from_label:
        raise ReviewError("Esa etiqueta no se puede elegir.")
    if not is_learnable_label(from_label):
        raise ReviewError("Desde esa etiqueta no se puede mover.")
    with opener(account) as g:
        if label not in target_labels(s, g.list_labels()):
            raise ReviewError(f"La etiqueta «{label}» no existe en Gmail.")
        if not g.select(from_label, readonly=True):
            raise ReviewError(f"No existe la etiqueta «{from_label}» en Gmail.")
        found = {m.uid: m for m in g.fetch([uid.encode() for uid, _ in items])}
        msgs = []
        for uid, msgid in items:
            m = found.get(uid)
            if m is None:
                raise ReviewError(f"Ese correo ya no está en «{from_label}». Recarga la página."
                                  if len(items) == 1 else
                                  f"Algún correo ya no está en «{from_label}». Recarga la página.")
            if (m.msgid or "") != msgid:
                raise ReviewError("El correo ha cambiado desde que se cargó la página. Recárgala.")
            if not m.msgid:
                raise ReviewError("Gmail no identifica este correo; muévelo desde Gmail.")
            msgs.append(m)
        # Gmail no quita por IMAP la etiqueta de la carpeta abierta (responde OK y no hace nada):
        # las etiquetas se cambian desde «Todos», localizando cada correo por su X-GM-MSGID.
        if not g.select_all_mail(readonly=False):
            raise ReviewError("No se pudo abrir «Todos» en Gmail.")
        visible, stuck = None, 0
        for m in msgs:
            uids = g.search("X-GM-MSGID", m.msgid)
            if not uids:
                raise ReviewError("Algún correo ya no está en Gmail. Recarga la página.")
            g.add_label(uids[0], label)
            g.remove_label(uids[0], from_label)
            # Gmail a veces responde OK a -X-GM-LABELS y no quita la etiqueta (el correo seguía en
            # «Por revisar» además de en la nueva): se comprueba y, si sigue, se quita por la carpeta.
            now = g.labels_of(uids[0])
            if from_label in now:
                if visible is None:
                    visible = set(g.list_labels())
                # Solo si el correo sigue en otra carpeta visible por IMAP (la nueva o Recibidos):
                # quitarlo de la última haría que Gmail aplicase su ajuste de borrado.
                if not (label in visible or "\\Inbox" in now) or not g.drop_from_label(from_label, m.msgid):
                    stuck += 1
            dbm.record(db, account.id, m.msgid, to_utc_iso(m.date), m.sender, label, "panel", 1)  # ver suggest.py
    db.commit()
    if stuck:
        raise ReviewError(f"Gmail les ha puesto «{label}», pero a {stuck} no les ha quitado «{from_label}». "
                          "Quítasela desde Gmail." if stuck > 1 else
                          f"Gmail le ha puesto «{label}», pero no le ha quitado «{from_label}». "
                          "Quítasela desde Gmail.")
    return msgs


def add_sender_rule(s: Settings, account_id: str, sender: str, label: str) -> bool:
    """Añade al fichero de reglas manuales `address = sender -> label`. False si ya había una
    regla manual para esa dirección (no se duplica ni se cambia)."""
    sender = sender.strip().lower()
    rule = Rule(kind="address", value=sender, label=label, source="manual")
    try:
        validate_rule(rule)
    except ValueError as ex:
        raise ReviewError(f"No se pudo crear la regla: {ex}") from ex
    manual = [r for r in load_rules(s, account_id) if r.source == "manual"]
    if any(r.kind == "address" and r.value.lower() == sender for r in manual):
        return False
    path = manual_rules_path(s, account_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    before = path.read_text(encoding="utf-8") if path.exists() else ""
    text = (before.rstrip("\n") + "\n\n" if before.strip() else "") + (
        "# Añadida desde el panel al clasificar un correo de «Por revisar».\n"
        f"[[rule]]\nmatch = \"address\"\nvalue = {toml_str(sender)}\nlabel = {toml_str(label)}\n")
    tomllib.loads(text)  # valida antes de escribir
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    return True
