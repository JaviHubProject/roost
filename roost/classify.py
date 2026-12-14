"""Clasificación de un correo a partir de su remitente.

Lógica pura, sin red ni disco: fácil de leer y de probar.

Tipos de regla:
  address  coincide la dirección completa      (alguien@ejemplo.com)
  domain   coincide el dominio o un subdominio  (ejemplo.com -> news.ejemplo.com)
  regex    expresión regular sobre la dirección (sin distinguir mayúsculas)

Las reglas se evalúan en orden y gana la primera que coincide.
"""

from __future__ import annotations

import email.header
import email.utils
import re
from dataclasses import dataclass
from functools import lru_cache

KINDS = ("address", "domain", "regex")
RESERVED_PREFIXES = ("[gmail]", "inbox")


@dataclass(frozen=True)
class Rule:
    kind: str
    value: str
    label: str
    source: str = "manual"  # "manual" | "learned"


@dataclass(frozen=True)
class Decision:
    label: str | None
    rule: Rule | None


def validate_label(label: str) -> None:
    if not label or not label.strip():
        raise ValueError("la etiqueta no puede estar vacía")
    if label != label.strip() or label.startswith("/") or label.endswith("/") or "//" in label:
        raise ValueError(f"etiqueta mal formada: '{label}'")
    if label.lower().startswith(RESERVED_PREFIXES):
        raise ValueError(f"no se puede usar una etiqueta del sistema: '{label}'")
    if any(c in label for c in '"\r\n\\'):
        raise ValueError(f"la etiqueta contiene caracteres no permitidos: '{label}'")


def validate_rule(rule: Rule) -> None:
    if rule.kind not in KINDS:
        raise ValueError(f"tipo de regla desconocido '{rule.kind}' (usa {', '.join(KINDS)})")
    if not rule.value:
        raise ValueError("la regla no tiene valor")
    validate_label(rule.label)
    if rule.kind == "address" and "@" not in rule.value:
        raise ValueError(f"'{rule.value}' no parece una dirección de correo")
    if rule.kind == "domain" and ("@" in rule.value or "." not in rule.value):
        raise ValueError(f"'{rule.value}' no parece un dominio")
    if rule.kind == "regex":
        try:
            re.compile(rule.value)
        except re.error as e:
            raise ValueError(f"expresión regular no válida: {e}") from e


def decode_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(email.header.make_header(email.header.decode_header(value)))
    except Exception:
        return value


def parse_sender(from_header: str | None) -> str:
    """Devuelve la dirección del remitente en minúsculas ('' si no hay)."""
    if not from_header:
        return ""
    _, addr = email.utils.parseaddr(decode_header(from_header))
    addr = addr.strip().lower()
    return addr if "@" in addr else ""


def sender_domain(sender: str) -> str:
    return sender.rsplit("@", 1)[1] if "@" in sender else ""


@lru_cache(maxsize=1024)
def _compiled(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.IGNORECASE)


def matches(rule: Rule, sender: str) -> bool:
    if not sender:
        return False
    if rule.kind == "address":
        return sender == rule.value.lower()
    if rule.kind == "domain":
        dom = sender_domain(sender)
        val = rule.value.lower().lstrip(".")
        return dom == val or dom.endswith("." + val)
    if rule.kind == "regex":
        return _compiled(rule.value).search(sender) is not None
    return False


def classify(rules: list[Rule], sender: str, fallback_label: str = "") -> Decision:
    for rule in rules:
        if matches(rule, sender):
            return Decision(rule.label, rule)
    return Decision(fallback_label or None, None)
