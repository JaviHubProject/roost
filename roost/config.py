"""Carga y validación de la configuración local (config/roost.toml y config/rules/).

Nada de lo que hay aquí contiene cuentas ni reglas: todo sale de los ficheros
de config/ de cada instalación.
"""

from __future__ import annotations

import ipaddress
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from roost.classify import Rule, validate_label, validate_rule

ACCOUNT_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
TIME_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

DEFAULT_NETWORKS = [
    "127.0.0.0/8",
    "::1/128",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "100.64.0.0/10",  # Tailscale (CGNAT)
    "fc00::/7",
    "fe80::/10",
]


class ConfigError(Exception):
    pass


@dataclass
class Account:
    id: str
    email: str
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993


@dataclass
class Settings:
    base_dir: Path
    accounts: list[Account]
    timezone: str = "UTC"
    mode: str = "simulate"  # "simulate" | "apply"
    fallback_label: str = ""
    classify_every_minutes: int = 10
    lookback_days: int = 1
    max_per_run: int = 300
    learn_min_messages: int = 2
    learn_max_per_label: int = 500
    learn_ignore_labels: list[str] = field(default_factory=list)
    alerts_enabled: bool = False
    alerts_labels: list[str] = field(default_factory=list)
    alerts_starred_replies: bool = False
    alerts_every_minutes: int = 5
    digest_enabled: bool = False
    digest_time: str = "08:00"
    ntfy_server: str = "https://ntfy.sh"
    ntfy_priority: str = "default"
    web_port: int = 8080
    web_allowed_networks: list[str] = field(default_factory=lambda: list(DEFAULT_NETWORKS))
    web_session_hours: int = 12
    security_label: str = ""  # vacío = desactivado
    security_extra_keywords: list[str] = field(default_factory=list)
    idle: bool = True  # el worker espera correo nuevo con IMAP IDLE y lo clasifica al llegar
    keep_days: int = 365  # días que se guardan en data/roost.db los correos clasificados y el historial
    alerts_errors_after: int = 3  # avisar por ntfy si una cuenta falla tantas veces seguidas (0 = no)
    backup_enabled: bool = True  # copia diaria en data/backups (sin la clave de cifrado)
    backup_keep: int = 7
    backup_time: str = "03:30"

    @property
    def config_dir(self) -> Path:
        return self.base_dir / "config"

    @property
    def data_dir(self) -> Path:
        return self.base_dir / "data"

    @property
    def rules_dir(self) -> Path:
        return self.config_dir / "rules"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "roost.db"

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def apply(self) -> bool:
        return self.mode == "apply"

    def account(self, account_id: str) -> Account:
        for a in self.accounts:
            if a.id == account_id:
                return a
        raise ConfigError(f"No existe la cuenta '{account_id}' en config/roost.toml")


def base_dir() -> Path:
    return Path(os.environ.get("ROOST_HOME", Path.cwd())).resolve()


def _get(d: dict, key: str, typ, default):
    v = d.get(key, default)
    if not isinstance(v, typ) or (typ is int and isinstance(v, bool)):
        raise ConfigError(f"'{key}' debe ser de tipo {typ.__name__}")
    return v


def load_settings(base: Path | None = None) -> Settings:
    base = base or base_dir()
    path = base / "config" / "roost.toml"
    if not path.exists():
        raise ConfigError(f"No encuentro {path}. Ejecuta el instalador o copia examples/roost.example.toml")
    with path.open("rb") as f:
        raw = tomllib.load(f)
    return parse_settings(raw, base)


def parse_settings(raw: dict, base: Path) -> Settings:
    gen = raw.get("general", {})
    learn = raw.get("learning", {})
    alerts = raw.get("alerts", {})
    digest = raw.get("digest", {})
    ntfy = raw.get("ntfy", {})
    web = raw.get("web", {})
    security = raw.get("security", {})
    backup = raw.get("backup", {})

    accounts = []
    seen = set()
    for a in raw.get("account", []):
        aid = str(a.get("id", ""))
        email = str(a.get("email", ""))
        if not ACCOUNT_ID.match(aid):
            raise ConfigError(f"id de cuenta no válido: '{aid}' (minúsculas, números, - y _)")
        if aid in seen:
            raise ConfigError(f"id de cuenta repetido: '{aid}'")
        if "@" not in email:
            raise ConfigError(f"email no válido en la cuenta '{aid}'")
        seen.add(aid)
        accounts.append(Account(
            id=aid,
            email=email,
            imap_host=_get(a, "imap_host", str, "imap.gmail.com"),
            imap_port=_get(a, "imap_port", int, 993),
        ))

    s = Settings(
        base_dir=base,
        accounts=accounts,
        timezone=_get(gen, "timezone", str, "UTC"),
        mode=_get(gen, "mode", str, "simulate"),
        fallback_label=_get(gen, "fallback_label", str, ""),
        classify_every_minutes=_get(gen, "classify_every_minutes", int, 10),
        lookback_days=_get(gen, "lookback_days", int, 1),
        max_per_run=_get(gen, "max_per_run", int, 300),
        learn_min_messages=_get(learn, "min_messages", int, 2),
        learn_max_per_label=_get(learn, "max_per_label", int, 500),
        learn_ignore_labels=list(_get(learn, "ignore_labels", list, [])),
        alerts_enabled=_get(alerts, "enabled", bool, False),
        alerts_labels=list(_get(alerts, "labels", list, [])),
        alerts_starred_replies=_get(alerts, "starred_replies", bool, False),
        alerts_every_minutes=_get(alerts, "every_minutes", int, 5),
        digest_enabled=_get(digest, "enabled", bool, False),
        digest_time=_get(digest, "time", str, "08:00"),
        ntfy_server=_get(ntfy, "server", str, "https://ntfy.sh").rstrip("/"),
        ntfy_priority=_get(ntfy, "priority", str, "default"),
        web_port=_get(web, "port", int, 8080),
        web_allowed_networks=list(_get(web, "allowed_networks", list, DEFAULT_NETWORKS)),
        web_session_hours=_get(web, "session_hours", int, 12),
        security_label=_get(security, "label", str, ""),
        security_extra_keywords=list(_get(security, "extra_keywords", list, [])),
        idle=_get(gen, "idle", bool, True),
        keep_days=_get(gen, "keep_days", int, 365),
        alerts_errors_after=_get(alerts, "errors_after", int, 3),
        backup_enabled=_get(backup, "enabled", bool, True),
        backup_keep=_get(backup, "keep", int, 7),
        backup_time=_get(backup, "time", str, "03:30"),
    )

    if s.security_label:
        try:
            validate_label(s.security_label)
        except ValueError as e:
            raise ConfigError(f"security.label: {e}") from e
    if not all(isinstance(k, str) and k.strip() for k in s.security_extra_keywords):
        raise ConfigError("security.extra_keywords debe ser una lista de frases de texto")

    if s.mode not in ("simulate", "apply"):
        raise ConfigError("general.mode debe ser 'simulate' o 'apply'")
    try:
        ZoneInfo(s.timezone)
    except Exception as e:
        raise ConfigError(f"Zona horaria no válida: {s.timezone}") from e
    if not TIME_HHMM.match(s.digest_time):
        raise ConfigError("digest.time debe tener formato HH:MM")
    if not TIME_HHMM.match(s.backup_time):
        raise ConfigError("backup.time debe tener formato HH:MM")
    if s.alerts_errors_after < 0:
        raise ConfigError("alerts.errors_after debe ser >= 0 (0 = sin aviso)")
    if s.keep_days < 31:
        raise ConfigError("general.keep_days debe ser >= 31 (el historial se puede deshacer durante 30 días)")
    if not s.ntfy_server.startswith(("https://", "http://")):
        raise ConfigError("ntfy.server debe empezar por https:// o http://")
    for n in s.web_allowed_networks:
        try:
            ipaddress.ip_network(n, strict=False)
        except ValueError as e:
            raise ConfigError(f"Red no válida en web.allowed_networks: {n}") from e
    for name in ("classify_every_minutes", "lookback_days", "max_per_run",
                 "learn_min_messages", "learn_max_per_label", "alerts_every_minutes",
                 "web_session_hours", "backup_keep"):
        if getattr(s, name) < 1:
            raise ConfigError(f"{name} debe ser >= 1")
    return s


# ---------- Reglas ----------

def _load_rules_file(path: Path, source: str) -> list[Rule]:
    if not path.exists():
        return []
    with path.open("rb") as f:
        raw = tomllib.load(f)
    rules = []
    for i, r in enumerate(raw.get("rule", []), 1):
        rule = Rule(
            kind=str(r.get("match", "")),
            value=str(r.get("value", "")),
            label=str(r.get("label", "")),
            source=source,
        )
        try:
            validate_rule(rule)
        except ValueError as e:
            raise ConfigError(f"{path.name}, regla {i}: {e}") from e
        rules.append(rule)
    return rules


def manual_rules_path(s: Settings, account_id: str) -> Path:
    return s.rules_dir / f"{account_id}.toml"


def learned_rules_path(s: Settings, account_id: str) -> Path:
    return s.rules_dir / f"{account_id}.learned.toml"


def load_rules(s: Settings, account_id: str) -> list[Rule]:
    """Reglas manuales primero (mandan), después las aprendidas."""
    return (_load_rules_file(manual_rules_path(s, account_id), "manual")
            + _load_rules_file(learned_rules_path(s, account_id), "learned"))


def toml_str(v: str) -> str:
    out = ['"']
    for ch in v:
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append("\\u%04x" % ord(ch))
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def write_learned_rules(s: Settings, account_id: str, rules: list[Rule], header: str = "") -> Path:
    path = learned_rules_path(s, account_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Reglas aprendidas por `roost learn --apply`. Se regeneran en cada aprendizaje.",
        "# Para fijar o corregir una regla, ponla en el fichero manual (sin .learned): manda sobre estas.",
    ]
    if header:
        lines.append("# " + header)
    for r in rules:
        lines += ["", "[[rule]]",
                  f"match = {toml_str(r.kind)}",
                  f"value = {toml_str(r.value)}",
                  f"label = {toml_str(r.label)}"]
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    return path
