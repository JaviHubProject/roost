"""Aprendizaje de reglas a partir del correo que la persona ya ha etiquetado.

Idea: si todos los correos de un remitente están en UNA sola etiqueta, se
propone la regla `address remitente -> etiqueta`. Si el remitente aparece en
varias etiquetas es ambiguo y NO se crea regla (se informa para que la persona
decida con una regla manual).

Excepción: etiquetas anidadas. Si las etiquetas del remitente forman una cadena
padre -> hija ("Compras" y "Compras/Tiendas") y la más concreta reúne al menos
el 90 % de los correos de cada etiqueta más general, se aprende la más
concreta: la persona pone las dos, pero la que decide es la hija.

Lógica pura: recibe observaciones (etiqueta, remitente) y devuelve reglas.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Iterable

from roost.classify import RESERVED_PREFIXES, Rule, classify, validate_label


@dataclass
class LearnResult:
    rules: list[Rule] = field(default_factory=list)
    # remitente -> {etiqueta: nº de correos}
    ambiguous: dict[str, dict[str, int]] = field(default_factory=dict)
    # remitente -> (etiqueta, nº de correos) con menos correos que el mínimo
    too_few: dict[str, tuple[str, int]] = field(default_factory=dict)
    # remitente -> (etiqueta aprendida, etiqueta de la regla manual que ya manda)
    conflicts: dict[str, tuple[str, str]] = field(default_factory=dict)
    # remitentes que ya cubre una regla manual con la misma etiqueta
    redundant: list[str] = field(default_factory=list)
    # remitente -> {etiqueta: nº de correos}, resueltos eligiendo la subetiqueta más concreta
    nested: dict[str, dict[str, int]] = field(default_factory=dict)


NESTED_SHARE = 0.9


def nested_choice(labels: dict[str, int]) -> str | None:
    """La subetiqueta más concreta si `labels` es una cadena padre -> hija dominada por ella; si no, None."""
    if len(labels) < 2:
        return None
    deepest = max(labels, key=lambda l: (l.count("/"), l))
    if not all(deepest.startswith(l + "/") for l in labels if l != deepest):
        return None
    if any(labels[deepest] < NESTED_SHARE * n for l, n in labels.items() if l != deepest):
        return None
    return deepest


def is_learnable_label(label: str, ignore: Iterable[str] = ()) -> bool:
    if label.lower().startswith(RESERVED_PREFIXES):
        return False
    if label in set(ignore):
        return False
    try:
        validate_label(label)
    except ValueError:
        return False
    return True


def learn_rules(
    observations: Iterable[tuple[str, str]],
    *,
    min_messages: int = 2,
    ignore_labels: Iterable[str] = (),
    manual_rules: list[Rule] | None = None,
) -> LearnResult:
    """
    observations: pares (etiqueta, remitente), uno por correo y etiqueta.
    Un correo con dos etiquetas aporta dos observaciones (y su remitente será ambiguo,
    salvo que sean una etiqueta y su subetiqueta: ver nested_choice).
    """
    ignore = set(ignore_labels)
    by_sender: dict[str, Counter] = defaultdict(Counter)
    for label, sender in observations:
        sender = (sender or "").strip().lower()
        if "@" not in sender or not is_learnable_label(label, ignore):
            continue
        by_sender[sender][label] += 1

    result = LearnResult()
    manual = manual_rules or []
    for sender in sorted(by_sender):
        labels = by_sender[sender]
        if len(labels) > 1:
            chosen = nested_choice(labels)
            if chosen is None:
                result.ambiguous[sender] = dict(sorted(labels.items()))
                continue
            result.nested[sender] = dict(sorted(labels.items()))
            labels = Counter({chosen: labels[chosen]})
        (label, count), = labels.items()
        if count < min_messages:
            result.too_few[sender] = (label, count)
            continue
        decided = classify(manual, sender).label
        if decided == label:
            result.redundant.append(sender)
            continue
        if decided is not None:
            result.conflicts[sender] = (label, decided)
            continue
        result.rules.append(Rule("address", sender, label, source="learned"))

    result.rules.sort(key=lambda r: (r.label.lower(), r.value))
    return result
