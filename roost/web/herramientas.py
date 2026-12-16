"""Sección Herramientas del panel: HTML de sus páginas (las rutas están en server.py).

- Acciones en masa: formulario de filtros (GET /tools) → vista previa leída de Gmail
  (/tools/preview, sin cambiar nada) → acción confirmada (POST /tools/run, en segundo plano).
- Remitentes, Pesados y Bajas: análisis de solo lectura, con enlace a la acción en masa ya
  rellenada para ese remitente o tamaño.

Todo texto que viene de Gmail se escapa con html.escape antes de ponerlo en la página.
"""

from __future__ import annotations

import html
import logging
from concurrent.futures import wait
from urllib.parse import urlencode, urlparse

from roost import history, tools
from roost.config import Settings, load_rules
from roost.web import live

log = logging.getLogger("roost.web")
e = html.escape

TABS = (("/tools", "Acciones en masa"), ("/tools/senders", "Remitentes"),
        ("/tools/heavy", "Pesados"), ("/tools/unsubscribe", "Bajas"), ("/tools/history", "Historial"))


def tabs(active: str) -> str:
    links = "".join(f"<a class='{'on' if h == active else ''}' href='{h}'>{e(t)}</a>" for h, t in TABS)
    return f"<div class='title'><h1>Herramientas</h1></div><div class='pills tooltabs'>{links}</div>"


def _options(opts, current: str) -> str:
    return "".join(f"<option value='{e(k)}'{' selected' if k == current else ''}>{e(t)}</option>" for k, t in opts)


def chosen_accounts(s: Settings, account: str):
    """Las cuentas elegidas ("" = todas) o None si el id no existe."""
    if not account:
        return list(s.accounts)
    acc = [a for a in s.accounts if a.id == account]
    return acc or None


def known_labels(s: Settings) -> list[str]:
    """Etiquetas que Roost conoce sin preguntar a Gmail (las de las reglas), para sugerir en el formulario."""
    out = {s.fallback_label} if s.fallback_label else set()
    for a in s.accounts:
        try:
            out |= {r.label for r in load_rules(s, a.id)}
        except Exception:  # noqa: BLE001 - solo son sugerencias
            pass
    return sorted(out, key=str.lower)


def _account_select(s: Settings, current: str, name: str = "account", all_text: str = "Todas las cuentas") -> str:
    opts = [("", all_text)] + [(a.id, f"{a.id} · {a.email}") for a in s.accounts]
    return f"<select id='t-{name}' name='{name}'>{_options(opts, current)}</select>"


def _field(fid: str, text: str, control: str, hint: str = "") -> str:
    hint = f"<small class='note'>{e(hint)}</small>" if hint else ""
    return f"<div class='field'><label for='{fid}'>{e(text)}</label>{control}{hint}</div>"


def form_page(s: Settings, q: dict, msg: str = "", err: str = "") -> str:
    """Formulario de filtros. `q`: valores para rellenarlo (de la URL)."""
    v = {k: str(q.get(k, "") or "") for k in ("account", "label", "sender", "after", "before", "subject", "state",
                                              "min_mb", "category", "age", "where", "extra", "attachment")}
    labels = "".join(f"<option value='{e(x)}'>" for x in known_labels(s))
    inp = "<input id='t-{0}' name='{0}' value='{1}'{2}>"
    notice = ((f"<p class='msg ok' role='status'>{e(msg)}</p>" if msg else "")
              + (f"<p class='msg error' role='alert'>{e(err)}</p>" if err else ""))
    check = " checked" if v["attachment"] == "1" else ""
    return (
        tabs("/tools") + notice
        + "<p class='note'>Elige los filtros y pulsa <b>Ver correos</b>: verás cuántos son y una muestra, "
        "sin cambiar nada. Después eliges qué hacer con ellos. Los destacados nunca se tocan, y lo que "
        "va a la Papelera se puede recuperar durante 30 días.</p>"
        "<form class='card toolform' method='get' action='/tools/preview'>"
        "<div class='fgrid'>"
        + _field("t-account", "Cuenta", _account_select(s, v["account"]))
        + _field("t-label", "Etiqueta (opcional)",
                 inp.format("label", e(v["label"]), " list='t-etiquetas' autocomplete='off' maxlength='200'")
                 + f"<datalist id='t-etiquetas'>{labels}</datalist>",
                 "Se busca dentro de esa etiqueta. Vacío: en todo el correo.")
        + _field("t-sender", "Remitente (opcional)",
                 inp.format("sender", e(v["sender"]), " placeholder='ana@ejemplo.com o ejemplo.com' "
                            "autocomplete='off' maxlength='200'"))
        + _field("t-after", "Desde (opcional)", inp.format("after", e(v["after"]), " type='date'"))
        + _field("t-before", "Hasta (opcional)", inp.format("before", e(v["before"]), " type='date'"))
        + _field("t-age", "Antigüedad", f"<select id='t-age' name='age'>{_options(tools.AGES, v['age'])}</select>")
        + _field("t-subject", "El asunto contiene", inp.format("subject", e(v["subject"]), " maxlength='200'"))
        + _field("t-state", "Leídos", f"<select id='t-state' name='state'>{_options(tools.STATES, v['state'])}</select>")
        + _field("t-category", "Categoría de Gmail",
                 f"<select id='t-category' name='category'>{_options(tools.CATEGORIES, v['category'])}</select>")
        + _field("t-where", "Dónde están",
                 f"<select id='t-where' name='where'>{_options(tools.WHERE, v['where'])}</select>")
        + _field("t-min_mb", "Tamaño mínimo (MB)",
                 inp.format("min_mb", e(v["min_mb"]), " type='number' min='1' max='50' inputmode='numeric'"))
        + _field("t-extra", "Búsqueda extra de Gmail",
                 inp.format("extra", e(v["extra"]), " placeholder='p. ej. -from:banco.es filename:pdf' maxlength='300'"),
                 "Para lo que no está arriba, con la sintaxis del buscador de Gmail.")
        + "</div>"
        f"<label class='switch'><input type='checkbox' name='attachment' value='1'{check}>"
        "<span class='track' aria-hidden='true'></span><span>Solo con adjuntos</span></label>"
        "<button>Ver correos</button></form>")


def preview_api(s: Settings, app, vault, q: dict, csrf: str, fmt, gmail_link):
    """Vista previa: cuántos correos cumplen el filtro en cada cuenta y una muestra. No cambia nada.
    Devuelve (html, datos)."""
    first = {k: v[0] for k, v in q.items()}
    back = "/tools?" + urlencode(first)
    try:
        flt = tools.Filtro.from_form(first)
    except tools.ToolError as ex:
        return _back_error(str(ex), back), {"error": str(ex)}
    if flt.empty():
        why = "Pon al menos un filtro: sin ninguno serían todos los correos del buzón."
        return _back_error(why, back), {"error": why}
    accounts = chosen_accounts(s, first.get("account", ""))
    if accounts is None:
        return _back_error("Cuenta no válida.", back), {"error": "Cuenta no válida."}

    opener = app.opener_factory(vault)

    def one(acc):
        with opener(acc) as g:
            return tools.preview(g, acc.id, flt)

    futs = {acc.id: live.in_background(one, acc) for acc in accounts}
    wait(list(futs.values()), timeout=app.deadline)
    results, errors = {}, {}
    for acc in accounts:
        fut = futs[acc.id]
        if not fut.done():
            errors[acc.id] = live.timeout_error(app.deadline)
            continue
        try:
            results[acc.id] = fut.result()
        except tools.ToolError as ex:
            errors[acc.id] = str(ex)
        except Exception as ex:  # noqa: BLE001 - se enseña un aviso
            log.error("Vista previa de herramientas en %s: %s", acc.id, ex)
            errors[acc.id] = "No se pudo buscar en Gmail."

    total = sum(p.total for p in results.values())
    desc = "".join(f"<span class='chip'>{e(d)}</span> " for d in flt.describe())
    cards = []
    for acc in accounts:
        if acc.id in errors:
            cards.append(f"<div class='card'><h2>{e(acc.id)}</h2><p class='error'>{e(errors[acc.id])}</p>"
                         f"<a class='button' href='{e('/tools/preview?' + urlencode(first))}'>Reintentar</a></div>")
            continue
        p = results[acc.id]
        if p.missing_label:
            cards.append(f"<div class='card'><h2>{e(acc.id)} <span class='count'>0</span></h2>"
                         f"<p class='note'>Esta cuenta no tiene la etiqueta «{e(flt.label)}».</p></div>")
            continue
        rows = "".join(
            f"<tr><td class='date'>{e(fmt(m.date))}</td><td class='from'>{e(m.sender_display)}</td>"
            f"<td class='subject'>{_subject(m, acc.email, gmail_link)}</td></tr>" for m in p.sample)
        more = (f"<p class='note'>Los {len(p.sample)} más recientes de {p.total}.</p>" if p.total > len(p.sample) else "")
        table = (f"{more}<div class='scroll'><table class='stack subjects'><tr><th>Fecha</th><th>Remitente</th>"
                 f"<th>Asunto</th></tr>{rows}</table></div>" if p.sample else "<p class='note'>Ningún correo cumple el filtro.</p>")
        cards.append(f"<div class='card'><h2>{e(acc.id)} <span class='count'>{p.total}</span></h2>{table}</div>")

    action = _action_form(s, flt, first.get("account", ""), results, csrf) if total else ""
    body = (tabs("/tools")
            + f"<a class='back' href='{e(back)}'>← Cambiar filtros</a>"
            + f"<div class='card'><h2>Filtro</h2><p>{desc}</p>"
            f"<p class='note'>Búsqueda de Gmail: <code class='value'>{e(flt.raw())}</code></p>"
            f"<p class='tooltotal'><b>{total}</b> correo{'s' if total != 1 else ''} en total"
            + (" (faltan cuentas que no han respondido)" if errors else "") + "</p></div>"
            + action + "".join(cards))
    datos = {"filtro": flt.to_form(), "busqueda": flt.raw(), "total": total,
             "cuentas": [{"cuenta": a, "total": p.total} for a, p in results.items()],
             "errores": errors}
    return body, datos


def _subject(m, email: str, gmail_link) -> str:
    text = e(m.subject or "(sin asunto)")
    href = gmail_link(email, m.msgid)
    return (f"<a class='open-gmail-link' href='{e(href)}' target='_blank' rel='noopener noreferrer' "
            f"title='Abrir en Gmail'>{text}</a>") if href else text


def _back_error(text: str, back: str) -> str:
    return (tabs("/tools") + f"<div class='card retry'><p class='error'>{e(text)}</p>"
            f"<a class='button' href='{e(back)}'>Volver a los filtros</a></div>")


def _action_form(s: Settings, flt: tools.Filtro, account: str, results: dict, csrf: str) -> str:
    """Formulario de la acción, con el filtro y lo que se vio en la vista previa (n_<cuenta>)."""
    hidden = [("csrf", csrf), ("account", account)] + list(flt.to_form().items())
    hidden += [(f"n_{a}", str(p.total)) for a, p in results.items() if p.total]
    fields = "".join(f"<input type='hidden' name='{e(k)}' value='{e(v)}'>" for k, v in hidden)
    acts = [(k, t) for k, t in tools.ACTIONS if k != "unlabel" or flt.label]
    if flt.label:
        acts = [(k, t.replace("la etiqueta del filtro", f"«{flt.label}»")) for k, t in acts]
    total = sum(p.total for p in results.values())
    labels = "".join(f"<option value='{e(x)}'>" for x in known_labels(s))
    return (f"<form id='herramienta' class='card toolrun' method='post' action='/tools/run' "
            f"data-cargando='Aplicando en Gmail…'>{fields}<h2>¿Qué hacemos con ellos?</h2>"
            "<div class='fgrid'>"
            + _field("t-action", "Acción", f"<select id='t-action' name='accion' required>{_options(acts, 'trash')}</select>")
            + _field("t-new_label", "Etiqueta nueva",
                     "<input id='t-new_label' name='new_label' list='t-etiquetas2' autocomplete='off' maxlength='200'>"
                     f"<datalist id='t-etiquetas2'>{labels}</datalist>", "Solo para «Poner una etiqueta».")
            + _field("t-panel", "Contraseña del panel",
                     "<input id='t-panel' type='password' name='panel_password' autocomplete='current-password' required>",
                     "Se pide otra vez porque cambia muchos correos de golpe.")
            + "</div>"
            "<label class='switch'><input type='checkbox' name='confirmo' value='1' required>"
            "<span class='track' aria-hidden='true'></span>"
            f"<span>Confirmo que se aplique a {total} correo{'s' if total != 1 else ''}</span></label>"
            "<button>Aplicar</button>"
            "<p class='note'>Se hace en segundo plano, cuenta por cuenta: puedes seguir usando el panel. "
            "Si mientras tanto llegan bastantes correos nuevos que cumplen el filtro, se para y te pide "
            "repetir la vista previa.</p></form>")


# ---------- Análisis ----------

def _pills(base: str, name: str, opts, current: str, keep: dict) -> str:
    links = "".join(
        f"<a class='{'on' if k == current else ''}' href='{e(base + '?' + urlencode({**keep, name: k}))}'>{e(t)}</a>"
        for k, t in opts)
    return links


def analysis_filters(s: Settings, base: str, account: str, name: str, opts, current: str, title: str) -> str:
    keep_acc = {"account": account} if account else {}
    acc_opts = [("", "Todas")] + [(a.id, a.id) for a in s.accounts]
    accp = "<span class='lbl'>Cuenta</span>" + "".join(
        f"<a class='{'on' if k == account else ''}' href='{e(base + '?' + urlencode({name: current, **({'account': k} if k else {})}))}'>{e(t)}</a>"
        for k, t in acc_opts)
    return (f"<div class='filters tooltfil'><div class='pills'><span class='lbl'>{e(title)}</span>"
            f"{_pills(base, name, opts, current, keep_acc)}</div><div class='pills'>{accp}</div></div>")


def _run_all(app, vault, accounts, fn):
    """Ejecuta fn(g) en cada cuenta a la vez, con el límite de espera del panel. {cuenta: (resultado, error)}."""
    opener = app.opener_factory(vault)

    def one(acc):
        with opener(acc) as g:
            return fn(g)

    futs = {acc.id: live.in_background(one, acc) for acc in accounts}
    wait(list(futs.values()), timeout=app.deadline)
    out = {}
    for acc in accounts:
        fut = futs[acc.id]
        if not fut.done():
            out[acc.id] = (None, live.timeout_error(app.deadline))
            continue
        try:
            out[acc.id] = (fut.result(), "")
        except tools.ToolError as ex:
            out[acc.id] = (None, str(ex))
        except Exception as ex:  # noqa: BLE001
            log.error("Herramientas en %s: %s", acc.id, ex)
            out[acc.id] = (None, "No se pudo leer de Gmail.")
    return out


def _choice(q: dict, name: str, opts) -> str:
    v = q.get(name, [""])[0]
    return v if v in dict(opts) else opts[0][0]


def _scanned_note(total: int, read: int) -> str:
    if total > read:
        return f"<p class='note'>Analizados los {read} más recientes de {total}.</p>"
    return f"<p class='note'>{read} correo{'s' if read != 1 else ''} analizado{'s' if read != 1 else ''}.</p>"


def _bulk_href(account: str, **kw) -> str:
    return "/tools?" + urlencode({k: v for k, v in {"account": account, **kw}.items() if v})


def senders_api(s: Settings, app, vault, q: dict, fmt):
    account = q.get("account", [""])[0]
    days = _choice(q, "dias", tools.DAYS)
    accounts = chosen_accounts(s, account)
    head = tabs("/tools/senders") + analysis_filters(s, "/tools/senders", account, "dias", tools.DAYS, days, "Últimos")
    if accounts is None:
        return head + "<p class='error'>Cuenta no válida.</p>", {"error": "Cuenta no válida."}
    res = _run_all(app, vault, accounts, lambda g: tools.top_senders(g, int(days)))
    cards, datos = [], []
    for acc in accounts:
        r, err = res[acc.id]
        if err:
            cards.append(f"<div class='card'><h2>{e(acc.id)}</h2><p class='error'>{e(err)}</p></div>")
            continue
        total, read, rows = r
        top = max([x.count for x in rows] + [1])
        trs = "".join(
            f"<tr><td class='from'><b>{e(x.name or x.sender)}</b><br><small class='note'>{e(x.sender)}</small></td>"
            f"<td class='num'>{x.count}</td><td class='num'>{x.unread}</td><td class='num'>{e(tools.human_size(x.size))}</td>"
            f"<td class='bar'><meter min='0' max='{top}' value='{x.count}'></meter></td>"
            f"<td><a class='button small' href='{e(_bulk_href(acc.id, sender=x.sender))}'>Acciones</a></td></tr>"
            for x in rows)
        table = (f"<div class='scroll'><table class='senders'><tr><th>Remitente</th><th>Correos</th><th>Sin leer</th>"
                 f"<th>Ocupan</th><th></th><th></th></tr>{trs}</table></div>" if rows else "<p class='note'>Sin correos.</p>")
        cards.append(f"<div class='card'><h2>{e(acc.id)}</h2>{_scanned_note(total, read)}{table}</div>")
        datos.append({"cuenta": acc.id, "total": total, "analizados": read,
                      "remitentes": [{"remitente": x.sender, "nombre": x.name, "correos": x.count, "sin_leer": x.unread,
                                      "bytes": x.size} for x in rows]})
    intro = ("<p class='note'>Quién te manda más correo (sin contar el tuyo). Con <b>Acciones</b> vas a las "
             "acciones en masa con ese remitente ya puesto: ver sus correos, borrarlos, archivarlos…</p>")
    return head + intro + "".join(cards), {"dias": int(days), "cuentas": datos}


def heavy_api(s: Settings, app, vault, q: dict, fmt, gmail_link):
    account = q.get("account", [""])[0]
    mb = _choice(q, "mb", tools.SIZES)
    accounts = chosen_accounts(s, account)
    head = tabs("/tools/heavy") + analysis_filters(s, "/tools/heavy", account, "mb", tools.SIZES, mb, "Más de")
    if accounts is None:
        return head + "<p class='error'>Cuenta no válida.</p>", {"error": "Cuenta no válida."}
    res = _run_all(app, vault, accounts, lambda g: tools.heavy(g, int(mb)))
    cards, datos = [], []
    for acc in accounts:
        r, err = res[acc.id]
        if err:
            cards.append(f"<div class='card'><h2>{e(acc.id)}</h2><p class='error'>{e(err)}</p></div>")
            continue
        total, read, msgs = r
        size = sum(m.size for m in msgs)
        trs = "".join(
            f"<tr><td class='num'>{e(tools.human_size(m.size))}</td><td class='date'>{e(fmt(m.date))}</td>"
            f"<td class='from'>{e(m.sender_display)}</td><td class='subject'>{_subject(m, acc.email, gmail_link)}"
            + (" <span class='badge manual' title='Destacado: las acciones en masa no lo tocan'>★</span>"
               if "\\Starred" in m.labels else "") + "</td></tr>"
            for m in msgs)
        go = (f"<a class='button' href='{e(_bulk_href(acc.id, min_mb=mb))}'>Acciones con los de más de {e(mb)} MB</a>"
              if msgs else "")
        table = (f"<div class='scroll'><table class='stack subjects heavy'><tr><th>Tamaño</th><th>Fecha</th>"
                 f"<th>Remitente</th><th>Asunto</th></tr>{trs}</table></div>" if msgs
                 else "<p class='note'>Ningún correo tan grande.</p>")
        cards.append(f"<div class='card'><h2>{e(acc.id)} <span class='count'>{total}</span>"
                     f"<small>los mostrados ocupan {e(tools.human_size(size))}</small></h2>{go}{table}</div>")
        datos.append({"cuenta": acc.id, "total": total, "bytes_mostrados": size,
                      "correos": [{"bytes": m.size, "fecha": fmt(m.date), "remitente": m.sender_display,
                                   "asunto": m.subject} for m in msgs]})
    intro = ("<p class='note'>Los correos que más ocupan (adjuntos grandes), de mayor a menor. Gmail cuenta su "
             "espacio en la Papelera hasta que se vacía.</p>")
    return head + intro + "".join(cards), {"mb": int(mb), "cuentas": datos}


def unsubscribe_api(s: Settings, app, vault, q: dict, fmt):
    account = q.get("account", [""])[0]
    days = _choice(q, "dias", tools.DAYS)
    accounts = chosen_accounts(s, account)
    head = tabs("/tools/unsubscribe") + analysis_filters(s, "/tools/unsubscribe", account, "dias", tools.DAYS, days,
                                                         "Últimos")
    if accounts is None:
        return head + "<p class='error'>Cuenta no válida.</p>", {"error": "Cuenta no válida."}
    res = _run_all(app, vault, accounts, lambda g: tools.newsletters(g, int(days)))
    cards, datos = [], []
    for acc in accounts:
        r, err = res[acc.id]
        if err:
            cards.append(f"<div class='card'><h2>{e(acc.id)}</h2><p class='error'>{e(err)}</p></div>")
            continue
        total, read, rows = r

        def link(x) -> str:
            u = urlparse(x.unsubscribe)
            where = u.netloc if u.scheme == "https" else f"correo a {u.path}"
            return (f"<a class='button small' href='{e(x.unsubscribe)}' target='_blank' rel='noopener noreferrer' "
                    f"title='{e(where)}'>Darme de baja<span class='sr'> (se abre fuera del panel)</span></a>"
                    f"<br><small class='note'>{e(where[:60])}</small>")

        trs = "".join(
            f"<tr><td class='from'><b>{e(x.name or x.sender)}</b><br><small class='note'>{e(x.sender)}</small></td>"
            f"<td class='num'>{x.count}</td><td class='num'>{x.unread}</td><td>{link(x)}</td>"
            f"<td><a class='button small ghost' href='{e(_bulk_href(acc.id, sender=x.sender))}'>Acciones</a></td></tr>"
            for x in rows)
        table = (f"<div class='scroll'><table class='senders'><tr><th>Remitente</th><th>Correos</th><th>Sin leer</th>"
                 f"<th>Baja</th><th></th></tr>{trs}</table></div>" if rows
                 else "<p class='note'>Ningún boletín con enlace de baja.</p>")
        cards.append(f"<div class='card'><h2>{e(acc.id)} <span class='count'>{len(rows)}</span></h2>"
                     f"{_scanned_note(total, read)}{table}</div>")
        datos.append({"cuenta": acc.id, "total": total, "analizados": read,
                      "boletines": [{"remitente": x.sender, "correos": x.count, "sin_leer": x.unread,
                                     "baja": x.unsubscribe} for x in rows]})
    intro = ("<p class='note'>Boletines y avisos que traen enlace para darse de baja (cabecera List-Unsubscribe). "
             "Roost no lo pulsa: <b>Darme de baja</b> abre la página del remitente (o un correo ya preparado) y "
             "lo confirmas tú. Debajo ves adónde lleva. Hazlo solo con remitentes que reconozcas: con el correo "
             "basura, darse de baja confirma que tu dirección existe.</p>")
    return head + intro + "".join(cards), {"dias": int(days), "cuentas": datos}


# ---------- Historial ----------

STATE_BADGE = {"pendiente": "learned", "en curso": "manual", "hecho": "yes", "error": "no"}


def history_page(s: Settings, db, tasks, csrf: str, msg: str = "", err: str = "") -> str:
    """Los cambios hechos desde el panel, con «Deshacer» mientras se pueda, y las últimas tareas."""
    notice = ((f"<p class='msg ok' role='status'>{e(msg)}</p>" if msg else "")
              + (f"<p class='msg error' role='alert'>{e(err)}</p>" if err else ""))

    def when(dt) -> str:
        return dt.astimezone(s.tz).strftime("%d/%m/%Y %H:%M")

    def undo_cell(a: history.Action) -> str:
        if a.undone:
            return f"<span class='badge learned'>Deshecho</span> <small class='note'>{e(when(a.undone))}</small>"
        if not a.undoable():
            return "<small class='note'>Ya no se puede</small>"
        return (f"<form method='post' action='/history/undo' data-cargando='Preparando…'>"
                f"<input type='hidden' name='csrf' value='{e(csrf)}'><input type='hidden' name='id' value='{a.id}'>"
                f"<button class='small' title='Deshacer este cambio en Gmail'>Deshacer</button></form>")

    acts = history.actions(db)
    known = {a.id for a in s.accounts}
    rows = "".join(
        f"<tr><td class='date'>{e(when(a.created))}</td><td>{e(a.account)}</td>"
        f"<td><b>{e(history.KINDS.get(a.kind, a.kind))}</b>"
        + (f"<br><small class='note'>{e(a.summary)}</small>" if a.summary else "")
        + f"</td><td class='num'>{a.count}</td><td>{undo_cell(a) if a.account in known else ''}</td></tr>"
        for a in acts)
    table = (f"<div class='scroll'><table class='stack history'><tr><th>Fecha</th><th>Cuenta</th><th>Cambio</th>"
             f"<th>Correos</th><th></th></tr>{rows}</table></div>" if acts
             else "<p class='note'>Aún no has cambiado nada desde el panel.</p>")
    trows = "".join(
        f"<tr><td class='date'>{e(when(t.created))}</td><td>{e(t.account)}</td><td>{e(t.what)}</td>"
        f"<td><span class='badge {STATE_BADGE.get(t.state, 'no')}'>{e(t.state)}</span>"
        + (f"<br><small class='note'>{e(t.message)}</small>" if t.message else "") + "</td></tr>"
        for t in tasks)
    tasks_card = (f"<div class='card'><h2>Tareas recientes</h2><p class='note'>Cómo han terminado los cambios en "
                  f"segundo plano. Las que se cortaron al reiniciarse el panel no se repiten solas.</p>"
                  f"<div class='scroll'><table class='stack history'><tr><th>Fecha</th><th>Cuenta</th><th>Tarea</th>"
                  f"<th>Estado</th></tr>{trows}</table></div></div>") if tasks else ""
    return (tabs("/tools/history") + notice
            + f"<p class='note'>Lo que se ha cambiado en Gmail desde el panel: acciones en masa, correos clasificados "
              f"a mano, cambios de etiqueta y reglas aplicadas a correos anteriores. Se puede deshacer durante "
              f"{history.UNDO_DAYS} días (lo que Gmail guarda la Papelera). Deshacer no borra la regla que se "
              f"creara.</p>"
            + f"<div class='card'><h2>Cambios <span class='count'>{len(acts)}</span></h2>{table}</div>" + tasks_card)
