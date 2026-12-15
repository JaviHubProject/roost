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


def reclassify(s: Settings, account: Account, opener: Opener, db, uid: str, msgid: str, label: str):
    """Pone `label` al correo `uid` de «Por revisar» y le quita «Por revisar». Devuelve el mensaje.
    `msgid` (X-GM-MSGID/Message-ID que vio la página) evita tocar otro correo si los UID cambiaron."""
    if not s.fallback_label:
        raise ReviewError("No hay etiqueta «Por revisar» configurada (fallback_label).")
    if not uid.isdigit():
        raise ReviewError("Correo no válido.")
    try:
        validate_label(label)
    except ValueError as ex:
        raise ReviewError(f"Etiqueta no válida: {ex}") from ex
    if not is_learnable_label(label, [s.fallback_label]):
        raise ReviewError("Esa etiqueta no se puede elegir.")
    with opener(account) as g:
        if label not in target_labels(s, g.list_labels()):
            raise ReviewError(f"La etiqueta «{label}» no existe en Gmail.")
        if not g.select(s.fallback_label, readonly=False):
            raise ReviewError(f"No existe la etiqueta «{s.fallback_label}» en Gmail.")
        found = g.fetch([uid.encode()])
        if not found:
            raise ReviewError("Ese correo ya no está en «Por revisar».")
        m = found[0]
        if (m.msgid or "") != msgid:
            raise ReviewError("El correo ha cambiado desde que se cargó la página. Recárgala.")
        if not m.msgid:
            raise ReviewError("Gmail no identifica este correo; clasifícalo desde Gmail.")
        # Gmail no quita por IMAP la etiqueta de la carpeta abierta (responde OK y no hace nada):
        # las etiquetas se cambian desde «Todos», localizando el correo por su X-GM-MSGID.
        if not g.select_all_mail(readonly=False):
            raise ReviewError("No se pudo abrir «Todos» en Gmail.")
        uids = g.search("X-GM-MSGID", m.msgid)
        if not uids:
            raise ReviewError("Ese correo ya no está en Gmail.")
        g.add_label(uids[0], label)
        g.remove_label(uids[0], s.fallback_label)
    if m.msgid:
        dbm.record(db, account.id, m.msgid, to_utc_iso(m.date), m.sender, label, "manual", 1)
        db.commit()
    return m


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
