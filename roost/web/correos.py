"""Correos de una etiqueta (leídos en vivo de Gmail), «Por revisar» y reglas sugeridas."""

from __future__ import annotations

import logging
import re
from concurrent.futures import wait
from datetime import timezone
from urllib.parse import urlencode

from roost import db as dbm
from roost.classify import validate_label
from roost.config import Account, Settings
from roost.jobs import to_utc_iso
from roost.review import target_labels
from roost.suggest import Suggestion, suggestions
from roost.web import live, stats
from roost.web.resumen import DEFAULT_PERIOD
from roost.web.ui import PAST_SWITCH, _fmt, e, filter_bar, gmail_link, retry_box

log = logging.getLogger("roost.web")

MAX_SUBJECTS = 100
MAIL_ORDERS = (("recientes", "Más recientes"), ("antiguos", "Más antiguos"),
               ("remitente", "Remitente"), ("asunto", "Asunto"))  # correos en la lista de una etiqueta


def mail_order(value: str) -> str:
    return value if value in dict(MAIL_ORDERS) else MAIL_ORDERS[0][0]


def _order_back(f: dict) -> dict:
    """{"orden": ...} para volver a la lista con el mismo orden (nada si es el de por defecto)."""
    order = mail_order(f.get("orden", ""))
    return {} if order == MAIL_ORDERS[0][0] else {"orden": order}


_REPLY_PREFIX =re.compile(r"^\s*((re|rv|fwd?|reenviar|aw|wg)\s*:\s*)+", re.IGNORECASE)


def sort_mails(msgs: list, order: str) -> None:
    """Ordena la lista en su sitio. Remitente y asunto, de la A a la Z (sin «Re:»/«Fwd:» delante del
    asunto) y, a igualdad, los más recientes antes. Por fecha usa la cabecera Date y, a igualdad, el UID."""
    msgs.sort(key=lambda m: (to_utc_iso(m.date), int(m.uid)), reverse=order != "antiguos")
    if order == "remitente":
        msgs.sort(key=lambda m: (m.sender_display.removesuffix(f" <{m.sender}>") or m.sender).casefold())
    elif order == "asunto":
        msgs.sort(key=lambda m: _REPLY_PREFIX.sub("", m.subject or "").strip().casefold())


def result_text(r: dict) -> str:
    """Texto del resultado de clasificar (hecho, regla) o mover (movidos, a, reglas). Sin el aviso
    de los correos anteriores: ver past_text."""
    if done := r.get("hecho", ""):
        rule = {"nueva": f" Regla creada: los próximos correos de ese remitente irán a «{done}».",
                "ya": " Ya había una regla manual para ese remitente; no se ha cambiado."}.get(r.get("regla", ""), "")
        return f"Correo clasificado en «{done}».{rule}"
    if str(r.get("movidos", "")).isdigit() and (to := r.get("a", "")):
        n, rules = int(r["movidos"]), str(r.get("reglas", ""))
        text = f"{n} correo{'s' if n != 1 else ''} movido{'s' if n != 1 else ''} a «{to}»."
        if rules.isdigit():
            text += (f" Reglas nuevas: {rules}; los próximos de esos remitentes irán a «{to}»." if int(rules)
                     else " Esos remitentes ya tenían regla manual; no se ha cambiado.")
        return text
    return ""


def past_text(past) -> str:
    """Comienzo del aviso de que la regla se aplica a los correos anteriores ("" si no hay)."""
    past = str(past)
    if not past.isdigit() or not int(past):
        return ""
    who = "ese remitente" if past == "1" else f"esos {past} remitentes"
    return f"Aplicando la regla a los correos anteriores de {who} en segundo plano."


def suggestions_card(items: list[Suggestion], csrf: str, back: dict) -> str:
    """Reglas que Roost propone por lo que se ha clasificado a mano. `back`: adónde volver."""
    if not items:
        return ""
    hidden = "".join(f"<input type='hidden' name='{e(k)}' value='{e(v)}'>" for k, v in {"csrf": csrf, **back}.items())
    rows = "".join(
        f"<li><form class='suggest' method='post' action='/rules/suggest' data-cargando='Creando la regla…'>{hidden}"
        f"<input type='hidden' name='account' value='{e(x.account)}'><input type='hidden' name='sender' value='{e(x.sender)}'>"
        f"<input type='hidden' name='label' value='{e(x.label)}'>"
        f"<span><code class='value'>{e(x.sender)}</code> → <span class='chip'>{e(x.label)}</span> "
        f"<small class='note'>{x.times} veces a mano{'' if len({y.account for y in items}) == 1 else ' · ' + e(x.account)}</small></span>"
        f"{PAST_SWITCH}<button class='small'>Crear regla</button></form></li>"
        for x in items)
    return ("<div class='card suggestions'><h2>Reglas sugeridas</h2><p class='note'>Has clasificado a mano varios "
            "correos de estos remitentes, siempre en la misma etiqueta. Con una regla, los siguientes irán solos.</p>"
            f"<ul class='suggest-list'>{rows}</ul></div>")


def label_args(s: Settings, q):
    """(cuenta, etiqueta, periodo) de la consulta; la cuenta es None si no es válida."""
    label = q.get("label", [""])[0][:200]
    period = q.get("period", [DEFAULT_PERIOD])[0]
    period = period if period in stats.PERIOD_KEYS else DEFAULT_PERIOD
    try:
        acc = s.account(q.get("account", [""])[0])
        validate_label(label)
    except Exception:
        acc = None
    return acc, label, period


def label_notice(q) -> str:
    """Avisos de la lista de una etiqueta tras clasificar, mover o crear una regla (de la URL)."""
    first = {k: v[0] for k, v in q.items()}
    notice = f"<p class='msg ok' role='status'>{e(text)}</p>" if (text := result_text(first)) else ""
    if past := past_text(first.get("pasados", "")):
        notice += (f"<p class='msg ok' role='status'>{e(past)} Puedes seguir usando el panel; el avance "
                   f"se ve en <a href='/rules'>Reglas</a>.</p>")
    if ok := first.get("ok", ""):
        notice += f"<p class='msg ok' role='status'>{e(ok[:300])}</p>"
    if warn := q.get("aviso", [""])[0]:
        notice += f"<p class='msg error' role='alert'>{e(warn[:300])}</p>"
    return notice


def subjects_api(app, s: Settings, vault, q, csrf: str):
    acc, label, period = label_args(s, q)
    if acc is None:
        return "<p>Cuenta o etiqueta no válidas.</p>", {"error": "Cuenta o etiqueta no válidas."}
    return subjects(app, s, vault, acc, label, period, csrf, mail_order(q.get("orden", [""])[0]))


def subjects(app, s: Settings, vault, acc: Account, label: str, period: str, csrf: str = "",
             order: str = MAIL_ORDERS[0][0]):
    start = stats.period_start(period, s.tz)
    review = bool(s.fallback_label) and label == s.fallback_label and bool(csrf)

    def lhref(**kw) -> str:
        p = {"account": acc.id, "label": label, "period": period, "orden": order, **kw}
        if p["orden"] == MAIL_ORDERS[0][0]:
            p["orden"] = ""  # el orden por defecto no ensucia la URL
        return "/label?" + urlencode({k: v for k, v in p.items() if v})

    here = lhref()

    def read():
        with app.opener_factory(vault)(acc) as g:
            if not g.select(label, readonly=True):
                raise RuntimeError("esa etiqueta no existe en Gmail")
            crit = ["SINCE", start.strftime("%d-%b-%Y")] if start else ["ALL"]
            uids = g.search(*crit)
            # Si hay más de MAX_SUBJECTS: los más antiguos al pedir ese orden; si no, los más recientes.
            picked = uids[:MAX_SUBJECTS] if order == "antiguos" else uids[-MAX_SUBJECTS:]
            msgs = g.fetch(picked, with_subject=True)
            return len(uids), msgs, (target_labels(s, g.list_labels()) if csrf else [])

    fut = live.in_background(read)
    wait([fut], timeout=app.deadline)
    if not fut.done():  # sigue en segundo plano hasta el timeout de socket; nadie lo espera
        log.error("Asuntos de %s/%s: Gmail no respondió en %s s", acc.id, label, app.deadline)
        why = live.timeout_error(app.deadline)
        return f"<h1>{e(label)}</h1>" + retry_box(why, here), {"error": why, "tiempo_agotado": True}
    try:
        total, msgs, choices = fut.result()
    except Exception as ex:
        log.error("Asuntos de %s/%s: %s", acc.id, label, ex)
        why = "No se pudo leer la etiqueta en Gmail."
        return f"<h1>{e(label)}</h1>" + retry_box(why, here), {"error": why, "tiempo_agotado": False}
    if start:
        cutoff = start.astimezone(timezone.utc).isoformat(timespec="seconds")
        msgs = [m for m in msgs if to_utc_iso(m.date) >= cutoff]
    sort_mails(msgs, order)
    options = "<option value='' selected disabled>Elige etiqueta…</option>" + "".join(
        f"<option value='{e(c)}'>{e(c)}</option>" for c in choices)

    def review_card(m) -> str:
        """Tarjeta de cristal de «Por revisar»: el correo y el formulario para elegir su etiqueta."""
        fields = "".join(f"<input type='hidden' name='{k}' value='{e(v)}'>" for k, v in (
            ("csrf", csrf), ("account", acc.id), ("uid", m.uid), ("msgid", m.msgid), ("period", period),
            ("orden", order)))
        # sender_display es «Nombre <dirección>»: arriba solo el nombre, la dirección va debajo.
        who = m.sender_display.removesuffix(f" <{m.sender}>") if m.sender else m.sender_display
        who = who or m.sender or "?"
        initial = next((ch for ch in who if ch.isalnum()), "?").upper()
        sid = f"r{e(m.uid)}"
        href = gmail_link(acc.email, m.msgid)
        open_btn = (f"<a class='open-gmail' href='{e(href)}' target='_blank' rel='noopener noreferrer'>"
                    f"Abrir en Gmail<span class='sr'> (se abre fuera del panel)</span></a>") if href else ""
        return (f"<article class='glass review-item' aria-labelledby='{sid}'>"
                f"<div class='ri-head'><span class='avatar' aria-hidden='true'>{e(initial)}</span>"
                f"<div class='ri-who'><b class='ri-from'>{e(who)}</b>"
                f"<span class='ri-addr'>{e(m.sender)}</span></div>"
                f"<time class='ri-date'>{e(_fmt(m.date, s))}</time></div>"
                f"<p class='ri-subject' id='{sid}'>{e(m.subject or '(sin asunto)')}</p>{open_btn}"
                f"<form class='review' method='post' action='/review' data-cargando='Clasificando en Gmail…'>{fields}"
                f"<span class='glass-select'><select name='label' required aria-label='Etiqueta para este correo'>"
                f"{options}</select></span>"
                f"<label class='switch'><input type='checkbox' name='regla' value='1'>"
                f"<span class='track' aria-hidden='true'></span><span>Crear regla para este remitente</span></label>"
                f"{PAST_SWITCH}<button class='glass-btn'>Clasificar</button></form></article>")

    movable = bool(csrf) and not review and bool(msgs)
    pick = (lambda m: f"<td class='pick'><input type='checkbox' name='m' value='{e(m.uid)}:{e(m.msgid)}' "
                      f"form='mover' aria-label='Seleccionar: {e(m.subject or '(sin asunto)')}'></td>") if movable \
        else (lambda m: "")
    def subject_cell(m) -> str:
        """El asunto enlaza al correo en Gmail (tocar el resto de la fila marca su casilla)."""
        text = e(m.subject or "(sin asunto)")
        href = gmail_link(acc.email, m.msgid)
        return (f"<a class='open-gmail-link' href='{e(href)}' target='_blank' rel='noopener noreferrer' "
                f"title='Abrir en Gmail'>{text}</a>") if href else text

    rows = "".join(
        f"<tr>{pick(m)}<td class='date'>{e(_fmt(m.date, s))}</td><td class='from'>{e(m.sender_display)}</td>"
        f"<td class='subject'>{subject_cell(m)}</td></tr>" for m in msgs)
    head_pick = ("<th class='pick'><input type='checkbox' data-todos='m' aria-label='Seleccionar todos'></th>"
                 if movable else "")
    bulk = ""
    if movable:
        targets = [c for c in choices if c != label]
        opts = "<option value='' selected disabled>Mover a…</option>" + "".join(
            f"<option value='{e(c)}'>{e(c)}</option>" for c in targets)
        fields = "".join(f"<input type='hidden' name='{k}' value='{e(v)}'>" for k, v in (
            ("csrf", csrf), ("account", acc.id), ("from", label), ("period", period), ("orden", order)))
        bulk = (f"<form id='mover' class='bulk' method='post' action='/move' data-cargando='Cambiando etiquetas en Gmail…'>{fields}"
                f"<span class='glass-select'><select name='label' required "
                f"aria-label='Etiqueta nueva para los correos marcados'>{opts}</select></span>"
                f"<label class='switch'><input type='checkbox' name='regla' value='1'>"
                f"<span class='track' aria-hidden='true'></span><span>Crear regla para esos remitentes</span></label>"
                f"{PAST_SWITCH}<button class='glass-btn'>Cambiar etiqueta</button>"
                f"<p class='note'>Marca los correos: se les pone la etiqueta elegida y se les quita "
                f"«{e(label)}».</p></form>")
    pills = "".join(
        f"<a class='{'on' if k == period else ''}' href='{e(lhref(period=k))}'>{e(n)}</a>"
        for k, n in stats.PERIODS)
    orderp = "<span class='lbl'>Orden</span>" + "".join(
        f"<a class='{'on' if k == order else ''}' href='{e(lhref(orden=k))}'>{e(n)}</a>" for k, n in MAIL_ORDERS)
    datos = {"cuenta": acc.id, "etiqueta": label, "periodo": period, "orden": order,
             "total": total, "mostrados": len(msgs),
             "asuntos": [{"fecha": _fmt(m.date, s), "remitente": m.sender_display, "asunto": m.subject or ""}
                         for m in msgs]}
    return (f"<h1>{e(label)}</h1><div class='filters'><div class='pills'>{pills}</div>"
            f"<div class='pills'>{orderp}</div></div>"
            + filter_bar([
                ("Periodo", [(lhref(period=k), n, k == period) for k, n in stats.PERIODS]),
                ("Orden", [(lhref(orden=k), n, k == order) for k, n in MAIL_ORDERS])])
            + f"<p class='note'>{e(acc.id)} · {e(dict(stats.PERIODS)[period])} · "
            f"mostrando {len(msgs)} de {total} (leído ahora de Gmail, no se guarda)</p>"
            + (review_suggestions(s, acc, csrf, period) + review_list(msgs, choices, review_card) if review else
               f"<div class='card'>{bulk}<div class='scroll'><table class='stack subjects'><tr>{head_pick}<th>Fecha</th>"
               f"<th>Remitente</th><th>Asunto</th></tr>{rows}</table></div></div>")), datos


def review_suggestions(s: Settings, acc: Account, csrf: str, period: str) -> str:
    if not s.db_path.exists():
        return ""
    db = dbm.connect(s.db_path)
    try:
        items = suggestions(db, s, acc.id)
    finally:
        db.close()
    return suggestions_card(items, csrf, {"volver": "review", "period": period})


def review_list(msgs, choices, card) -> str:
    """«Por revisar» en estilo cristal: una tarjeta por correo sobre un fondo de luz suave."""
    if not msgs:
        return ("<section class='glass-zone'><div class='glass glass-empty'><b>Nada por revisar</b>"
                "<p>Todos los correos de este periodo tienen ya su etiqueta.</p></div></section>")
    intro = ("<div class='glass glass-intro'><b>Ninguna regla cubría estos correos</b>"
             "<p>Elige la etiqueta de cada uno: se le pone en Gmail y se le quita «Por revisar». "
             "Con <i>Crear regla</i>, los siguientes de ese remitente se clasificarán solos.</p></div>")
    if not choices:
        intro += "<p class='msg error'>No tienes etiquetas propias en Gmail a las que mover estos correos.</p>"
    return f"<section class='glass-zone'>{intro}<div class='review-list'>{''.join(map(card, msgs))}</div></section>"
