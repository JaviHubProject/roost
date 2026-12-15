"""Trabajos: clasificar, aprender reglas, alertas y resumen diario.

Cada función recibe `opener(account) -> GmailImap` para poder probarse con un
Gmail falso (ver tests/).
"""

from __future__ import annotations

import email.utils
import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from roost import db as dbm
from roost.classify import classify
from roost.config import Account, Settings, load_rules
from roost.imap import GmailImap
from roost.learn import LearnResult, is_learnable_label, learn_rules
from roost.notify import publish
from roost.vault import Vault, VaultError

log = logging.getLogger("roost")

Opener = Callable[[Account], GmailImap]


def default_opener(vault: Vault, timeout: int = 60) -> Opener:
    """`timeout`: segundos de espera de cada operación IMAP (conexión, lectura...)."""
    def open_(account: Account) -> GmailImap:
        return GmailImap(account.imap_host, account.imap_port, account.email,
                         vault.app_password(account.id), timeout=timeout)
    return open_


def to_utc_iso(date_header: str) -> str:
    try:
        dt = email.utils.parsedate_to_datetime(date_header)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds")
    except Exception:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------- Clasificar ----------

@dataclass
class ClassifyReport:
    account: str
    seen: int = 0
    already_labeled: int = 0
    no_rule: int = 0
    by_label: Counter = field(default_factory=Counter)
    details: list[tuple[str, str, str]] = field(default_factory=list)  # (remitente, etiqueta, origen)


def classify_account(s: Settings, account: Account, db, opener: Opener, apply: bool) -> ClassifyReport:
    rules = load_rules(s, account.id)
    rep = ClassifyReport(account.id)
    with opener(account) as g:
        if not g.select("INBOX", readonly=not apply):
            raise RuntimeError("No se pudo abrir INBOX")
        uids = g.search_recent_inbox(s.lookback_days)[-s.max_per_run:]
        for m in g.fetch(uids, with_subject=bool(s.security_label)):  # el asunto solo hace falta para seguridad
            rep.seen += 1
            if m.user_labels:
                rep.already_labeled += 1  # ya lo etiquetó la persona, un filtro o Roost
                continue
            d = classify(rules, m.sender, s.fallback_label, subject=m.subject,
                         security_label=s.security_label, security_extra=s.security_extra_keywords)
            if d.label is None:
                rep.no_rule += 1
                continue
            source = d.rule.source if d.rule else "fallback"
            if apply:
                g.add_label(m.uid, d.label)
            if m.msgid:
                dbm.record(db, account.id, m.msgid, to_utc_iso(m.date), m.sender, d.label, source, apply)
            rep.by_label[d.label] += 1
            rep.details.append((m.sender, d.label, source))
    db.commit()
    return rep


# ---------- Aprender ----------

def collect_observations(s: Settings, account: Account, opener: Opener) -> tuple[list, dict]:
    ignore = set(s.learn_ignore_labels) | ({s.fallback_label} if s.fallback_label else set())
    observations, per_label = [], {}
    with opener(account) as g:
        for label in g.list_labels():
            if not is_learnable_label(label, ignore):
                continue
            if not g.select(label, readonly=True):
                continue
            uids = g.search("ALL")[-s.learn_max_per_label:]
            msgs = g.fetch(uids)
            per_label[label] = len(msgs)
            observations += [(label, m.sender) for m in msgs]
    return observations, per_label


def learn_account(s: Settings, account: Account, opener: Opener) -> tuple[LearnResult, dict]:
    observations, per_label = collect_observations(s, account, opener)
    manual = [r for r in load_rules(s, account.id) if r.source == "manual"]
    ignore = set(s.learn_ignore_labels) | ({s.fallback_label} if s.fallback_label else set())
    result = learn_rules(observations, min_messages=s.learn_min_messages,
                         ignore_labels=ignore, manual_rules=manual)
    return result, per_label


# ---------- Alertas ----------

def _ntfy(s: Settings, vault: Vault, title: str, body: str, tags: list[str]) -> None:
    topic = vault.get("ntfy.topic")
    if not topic:
        raise VaultError("Falta el tema de ntfy: `roost secret set ntfy.topic`")
    publish(s.ntfy_server, topic, title, body, s.ntfy_priority, tags, vault.get("ntfy.token"))


def alert_reasons(s: Settings, account: Account, m, starred_threads: set[str]) -> list[str]:
    reasons = [f"Etiqueta {l}" for l in m.user_labels if l in s.alerts_labels]
    if (s.alerts_starred_replies and m.thrid in starred_threads
            and "\\Starred" not in m.labels and m.sender != account.email.lower()):
        reasons.append("Respuesta a un hilo destacado")
    return reasons


def run_alerts(s: Settings, vault: Vault, db, opener: Opener, send=None) -> int:
    """Revisa cada cuenta y avisa por ntfy. Si una cuenta falla, se registra y se siguen revisando las demás."""
    send = send or (lambda title, body: _ntfy(s, vault, title, body, ["envelope"]))
    sent = 0
    for account in s.accounts:
        try:
            sent += _alerts_account(s, account, db, opener, send)
        except Exception as e:
            log.error("%s: error en alertas: %s", account.id, e)
    return sent


def _alerts_account(s: Settings, account: Account, db, opener: Opener, send) -> int:
    sent = 0
    seed_key = f"alerts.seeded.{account.id}"
    seeding = dbm.get_meta(db, seed_key) is None  # 1ª vez: marca lo existente sin avisar
    with opener(account) as g:
        starred = set()
        if s.alerts_starred_replies and g.select_starred():
            starred = g.thread_ids(g.search("ALL"))
        if not g.select("INBOX", readonly=True):
            return 0  # sin INBOX no se siembra: se reintenta en la próxima pasada
        for m in g.fetch(g.search_recent_inbox(1)):
            if not m.msgid or db.execute("SELECT 1 FROM alerts_sent WHERE account=? AND msgid=?",
                                         (account.id, m.msgid)).fetchone():
                continue
            reasons = alert_reasons(s, account, m, starred)
            if not reasons:
                continue
            if not seeding:
                try:
                    send(f"{account.id}: {reasons[0]}", f"De: {m.sender}")
                except Exception as e:
                    log.warning("No se pudo enviar la alerta: %s", e)
                    continue  # se reintentará en la próxima pasada
                sent += 1
            db.execute("INSERT OR IGNORE INTO alerts_sent(account, msgid) VALUES (?,?)",
                       (account.id, m.msgid))
            db.commit()
    dbm.set_meta(db, seed_key, "1")
    db.commit()
    return sent


# ---------- Resumen diario ----------

def digest_text(s: Settings, db, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=1)).isoformat(timespec="seconds")
    rows = db.execute(
        "SELECT account, label, COUNT(*) FROM messages WHERE date >= ? "
        "GROUP BY account, label ORDER BY account, COUNT(*) DESC, label", (since,)).fetchall()
    if not rows:
        return "Sin correos clasificados en las últimas 24 h."
    out = []
    for acc in sorted({r[0] for r in rows}):
        items = [(l, n) for a, l, n in rows if a == acc]
        out.append(f"{acc} ({sum(n for _, n in items)})")
        out += [f"  {l}: {n}" for l, n in items]
    if not s.apply:
        out.append("(modo simulación: no se ha etiquetado nada en Gmail)")
    return "\n".join(out)


def digest_due(s: Settings, db, now: datetime | None = None) -> bool:
    local = (now or datetime.now(timezone.utc)).astimezone(s.tz)
    if local.strftime("%H:%M") < s.digest_time:
        return False
    return dbm.get_meta(db, "digest.last_date") != local.date().isoformat()


def run_digest(s: Settings, vault: Vault, db, now: datetime | None = None, send=None) -> str:
    now = now or datetime.now(timezone.utc)
    text = digest_text(s, db, now)
    send = send or (lambda title, body: _ntfy(s, vault, title, body, ["mailbox"]))
    send("Resumen de correo", text)
    dbm.set_meta(db, "digest.last_date", now.astimezone(s.tz).date().isoformat())
    db.commit()
    return text
