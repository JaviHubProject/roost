"""Sugerencias de reglas a partir de lo que clasificas a mano en «Por revisar».

Si has llevado a mano al menos MIN_TIMES correos de un mismo remitente a la misma etiqueta (y
nunca a otra), y no tiene regla manual, Roost propone crearla: así los siguientes se clasifican
solos. Se lee de data/roost.db (los correos clasificados desde el panel se guardan con
rule_source = 'panel'); no pregunta nada a Gmail.
"""

from __future__ import annotations

from dataclasses import dataclass

from roost.backfill import valid_sender
from roost.config import Settings, load_rules
from roost.learn import is_learnable_label

MIN_TIMES = 2
PANEL = "panel"  # rule_source de los correos clasificados a mano desde el panel


@dataclass
class Suggestion:
    account: str
    sender: str
    label: str
    times: int


def suggestions(db, s: Settings, account_id: str, min_times: int = MIN_TIMES, limit: int = 20) -> list[Suggestion]:
    try:
        manual = {r.value.lower() for r in load_rules(s, account_id) if r.source == "manual" and r.kind == "address"}
    except Exception:  # noqa: BLE001 - reglas con errores: sin sugerencias
        return []
    by_sender: dict[str, dict[str, int]] = {}
    for sender, label, n in db.execute(
            "SELECT sender, label, COUNT(*) FROM messages WHERE account=? AND rule_source=? GROUP BY sender, label",
            (account_id, PANEL)):
        counts = by_sender.setdefault(sender.lower(), {})
        counts[label] = counts.get(label, 0) + n
    out = []
    for sender, labels in by_sender.items():
        if len(labels) != 1 or sender in manual or not valid_sender(sender):
            continue  # a varias etiquetas es ambiguo; con regla manual ya está cubierto
        [(label, n)] = labels.items()
        if n >= min_times and is_learnable_label(label, [s.fallback_label]):
            out.append(Suggestion(account_id, sender, label, n))
    out.sort(key=lambda x: (-x.times, x.sender))
    return out[:limit]
