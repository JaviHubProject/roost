"""Clasificación de un correo a partir de su remitente.

Lógica pura, sin red ni disco: fácil de leer y de probar.

Tipos de regla:
  address  coincide la dirección completa      (alguien@ejemplo.com)
  domain   coincide el dominio o un subdominio  (ejemplo.com -> news.ejemplo.com)
  regex    expresión regular sobre la dirección (sin distinguir mayúsculas)

Las reglas se evalúan en orden y gana la primera que coincide.

Aparte, si está activada la etiqueta de seguridad ([security] en roost.toml), los correos
cuyo asunto habla de un problema de seguridad (incidente, brecha, filtración de datos,
actividad sospechosa...) van a esa etiqueta antes de mirar ninguna regla de remitente.
"""

from __future__ import annotations

import email.header
import email.utils
import re
import unicodedata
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


# ---------- Seguridad (por asunto) ----------

# Se comparan sobre el asunto normalizado (normalize_text): minúsculas, sin tildes y con
# cualquier signo convertido en un espacio. Por eso aquí no hay tildes ni guiones.
_SEC = (
    # Español
    r"\b(incidentes?|incidencias?|brechas?|violacion(es)?|problemas?|fallos?|alertas?|avisos?"
    r"|amenazas?|vulnerabilidad(es)?|riesgos?)( \w+)? de (la )?seguridad\b",
    r"\b(brechas?|filtracion(es)?|fugas?|violacion(es)?|robo|exposicion)( \w+)? de (tus |sus |los )?datos\b",
    r"\bactividad (sospechosa|inusual)\b",
    r"\b(inicio|intento)s? de sesion (sospechosos?|inusual(es)?|no autorizados?)\b",
    r"\baccesos? (no autorizados?|sospechosos?|indebidos?)\b",
    r"\bcuenta (ha sido |fue )?(comprometida|hackeada|pirateada)\b",
    r"\b(ciberataques?|ataques? informaticos?|suplantacion de identidad)\b",
    # Inglés
    r"\bsecurity (incident|breach|alert|issue|problem|notice|warning|vulnerabilit(y|ies))s?\b",
    r"\bdata (breach|leak|incident|exposure)s?\b",
    r"\bsuspicious (activity|sign in|login|log in)\b",
    r"\bunauthori[sz]ed (access|sign in|login|log in)\b",
    r"\b(account|password) (has been |was )?compromised\b|\bcompromised (account|password)\b",
)
SECURITY_PATTERNS = tuple(re.compile(p) for p in _SEC)


def normalize_text(text: str) -> str:
    """'¡Incidente de SEGURIDAD!' -> 'incidente de seguridad'."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", text or "") if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", plain.lower()).strip()


def security_match(subject: str, extra: tuple[str, ...] | list[str] = ()) -> str | None:
    """Frase del asunto que lo marca como correo de seguridad, o None.
    `extra`: frases propias de config ([security] extra_keywords), en texto normal."""
    text = normalize_text(subject)
    if not text:
        return None
    for p in SECURITY_PATTERNS:
        if m := p.search(text):
            return m.group(0)
    for phrase in extra:
        norm = normalize_text(phrase)
        if norm and re.search(rf"\b{re.escape(norm)}\b", text):
            return norm
    return None


def classify(rules: list[Rule], sender: str, fallback_label: str = "", subject: str = "",
             security_label: str = "", security_extra: tuple[str, ...] | list[str] = ()) -> Decision:
    """Etiqueta para un correo. Primero la de seguridad (si está activada y el asunto lo pide),
    después las reglas de remitente en orden y, si ninguna coincide, `fallback_label`."""
    if security_label and (hit := security_match(subject, security_extra)):
        return Decision(security_label, Rule("subject", hit, security_label, "security"))
    for rule in rules:
        if matches(rule, sender):
            return Decision(rule.label, rule)
    return Decision(fallback_label or None, None)
