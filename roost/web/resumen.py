"""Resumen: cifras por etiqueta leídas en vivo de Gmail, actividad de Roost y estado del worker."""

from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import urlencode

from roost import db as dbm
from roost import health
from roost.config import Settings
from roost.web import live, stats
from roost.web.ui import _when, ago, e, filter_bar, retry_box

DEFAULT_PERIOD = "24h"  # lo que se ve al entrar: lo más ligero; el resto de periodos se precarga
# Orden de las etiquetas en Estadísticas; el primero es el de por defecto.
ORDERS = (("carpetas", "Carpetas"), ("cantidad", "Cantidad"), ("recientes", "Más reciente"))


def stats_href(period: str, account: str, order: str, /, **kw) -> str:
    """Enlace a Estadísticas con esos filtros; `kw` cambia alguno (period=, account=, orden=).
    Los de por defecto no ensucian la URL."""
    p = {**{"period": period, "account": account, "orden": order}, **kw}
    if p["orden"] == ORDERS[0][0]:
        p["orden"] = ""
    return "/?" + urlencode({k: v for k, v in p.items() if v})


def account_tile(c: live.LiveCounts, href: str) -> str:
    """Casilla con el total de una cuenta. data-total (si lo hay) lo suma app.js al «Total» al llegar
    las cuentas que faltaban; data-pendiente, que esa aún no ha llegado."""
    if c.pending:
        value, data = "…", " data-pendiente='1'"
    else:
        value = "—" if c.total is None else str(c.total)
        data = "" if c.total is None or c.error else f" data-total='{c.total}'"
    return (f"<a class='tile' href='{e(href)}' title='Ver solo {e(c.account)}' data-cuenta='{e(c.account)}'{data}>"
            f"<span>{e(c.account)}</span><b>{value}</b></a>")


def account_datos(c: live.LiveCounts) -> dict:
    return {"cuenta": c.account, "total": c.total, "leido": c.fetched_at.isoformat(timespec="seconds"),
            "etiquetas": [{"etiqueta": lab, "correos": n} for lab, n in c.by_label],
            "error": c.error or None, "tiempo_agotado": c.timed_out, "pendiente": c.pending,
            "ocupada": c.busy or None}


def worker_notice(s: Settings, h: health.WorkerHealth, now: datetime | None = None) -> str:
    """Estado del worker (el que clasifica el correo) y de cada cuenta, para Resumen."""
    now = now or datetime.now(timezone.utc)
    out = ""
    if h.heartbeat is None:
        out += ("<p class='msg error' role='alert'>El worker aún no ha dado señales: hasta que arranque no se "
                "clasifica el correo. Con Docker, mira <code>docker compose ps</code>.</p>")
    elif not h.alive(now=now):
        out += (f"<p class='msg error' role='alert'>El worker no da señales desde el {e(_when(h.heartbeat, s))}: "
                f"no se está clasificando el correo. Mira <code>docker compose ps</code> y "
                f"<code>docker compose logs worker</code>.</p>")
    for aid, a in h.accounts.items():
        if a.fails:
            since = f" desde el {_when(a.error_at, s)}" if a.error_at else ""
            out += (f"<p class='msg error' role='alert'>{e(aid)}: no se ha podido clasificar "
                    f"({a.fails} {'vez' if a.fails == 1 else 'veces seguidas'}{e(since)}): {e(a.error[:200])}</p>")
    if h.heartbeat is not None and h.alive(now=now):
        oks = [a.ok for a in h.accounts.values() if a.ok]
        last = f" · última clasificación {ago((now - max(oks)).total_seconds())}" if oks else ""
        out += f"<p class='note worker'>Worker activo{e(last)}.</p>"
    return out


def read_health(s: Settings) -> health.WorkerHealth:
    if not s.db_path.exists():
        return health.WorkerHealth()
    db = dbm.connect(s.db_path)
    try:
        return health.read(db, [a.id for a in s.accounts])
    finally:
        db.close()


def _label_href(account: str, label: str, period: str) -> str:
    return "/label?" + urlencode({"account": account, "label": label, "period": period})


def _pinned_first(by_label, pinned: str):
    """«Por revisar» (`pinned`) va siempre arriba, sea cual sea el orden."""
    return [r for r in by_label if r[0] == pinned] + [r for r in by_label if r[0] != pinned]


def label_table(account: str, by_label, period: str, pinned: str = "", latest: dict | None = None,
                when=None) -> str:
    """Etiquetas en el orden de `by_label` (por cantidad, de más a menos), con «Por revisar» arriba.
    Con `latest` ({etiqueta: fecha ISO}) se ordenan por su último correo, el más reciente primero, y
    se enseña esa fecha formateada con `when`."""
    rows = list(by_label)
    if latest is not None:
        rows.sort(key=lambda r: latest.get(r[0], ""), reverse=True)
    rows = _pinned_first(rows, pinned)
    top = max(n for _, n in rows)
    pin = " class='pin'"  # fuera del f-string: Python 3.11 no admite las mismas comillas dentro de {…}

    def date(lab):
        iso = (latest or {}).get(lab)
        return f" <small class='when'>{e(when(iso))}</small>" if iso and when else ""

    return "<table>" + "".join(
        f"<tr{pin if lab == pinned else ''}><td><a href='{e(_label_href(account, lab, period))}'>"
        f"{e(lab)}</a>{date(lab)}</td><td class='num'>{n}</td>"
        f"<td class='bar'><meter min='0' max='{top}' value='{n}'></meter></td></tr>"
        for lab, n in rows) + "</table>"


def label_tree(account: str, by_label, period: str, pinned: str = "") -> str:
    """Etiquetas por carpetas, como en Gmail: «Padre/Hija» va dentro de «Padre», en un desplegable
    (<details>, sin JavaScript). Orden alfabético; «Por revisar» arriba. Una carpeta muestra la suma
    de la suya y sus subcarpetas (un correo con dos etiquetas cuenta en las dos)."""
    own = dict(by_label)
    root: dict = {}
    for lab in own:
        if lab == pinned:
            continue
        node = root
        for part in lab.split("/"):
            node = node.setdefault(part, {})

    def total(path: str, node: dict) -> int:
        return own.get(path, 0) + sum(total(f"{path}/{k}", v) for k, v in node.items())

    top = max([total(k, v) for k, v in root.items()] + [own.get(pinned, 0), 1])

    def row(path: str, name: str, n: int, folder: bool) -> str:
        label = (f"<a href='{e(_label_href(account, path, period))}'>{e(name)}</a>" if path in own
                 else f"<span>{e(name)}</span>")
        num = (f"<span class='num sum' title='Esta carpeta y sus subcarpetas'>{n}</span>" if folder
               else f"<span class='num'>{n}</span>")
        return f"<span class='tn'>{label}</span>{num}<meter min='0' max='{top}' value='{n}'></meter>"

    def items(prefix: str, node: dict) -> str:
        out = []
        for name in sorted(node, key=str.lower):
            path = f"{prefix}/{name}" if prefix else name
            kids = node[name]
            if kids:
                out.append(f"<li><details><summary class='trow'>{row(path, name, total(path, kids), True)}</summary>"
                           f"<ul>{items(path, kids)}</ul></details></li>")
            else:
                out.append(f"<li><div class='trow'>{row(path, name, own.get(path, 0), False)}</div></li>")
        return "".join(out)

    pin = (f"<li class='pin'><div class='trow'>{row(pinned, pinned, own[pinned], False)}</div></li>"
           if pinned in own else "")
    return f"<ul class='tree'>{pin}{items('', root)}</ul>"


def stats_args(s: Settings, q):
    """(periodo, cuenta elegida o "", orden, cuentas que se enseñan) de la consulta."""
    period = q.get("period", [DEFAULT_PERIOD])[0]
    period = period if period in stats.PERIOD_KEYS else DEFAULT_PERIOD
    account = q.get("account", [""])[0]
    account = account if account in [a.id for a in s.accounts] else ""
    shown = [a for a in s.accounts if not account or a.id == account]
    order = q.get("orden", [""])[0]
    order = order if order in dict(ORDERS) else ORDERS[0][0]
    return period, account, order, shown


def stats_page(app, s: Settings, vault, q, parts: bool = False):
    """Estadísticas. Con `parts` no espera a Gmail: las cuentas que no están en caché salen como
    tarjeta con la animación (y data-api) y app.js las pide de una en una a /api/cuenta, a la
    vez; cada una aparece en cuanto llega."""
    period, account, order, shown = stats_args(s, q)
    accounts = [a.id for a in s.accounts]
    opener = app.opener_factory(vault)
    # Por partes, las cuentas con cambios en marcha (una regla aplicándose…) salen cargando y no
    # se leen: sus cifras estarían a medias. app.js las pide cuando terminan.
    busy = {a.id: app.busy(a.id) for a in shown} if parts else {}
    got = app.live.get([a for a in shown if not busy.get(a.id)], period, stats.period_start(period, s.tz),
                       opener, deadline=app.deadline,
                       latest=order == "recientes",  # fechas solo con «Más reciente»: son más consultas
                       wait_for=not parts)
    got = {c.account: c for c in got}
    now = datetime.now(timezone.utc)
    counts = [got.get(a.id) or live.LiveCounts(a.id, now, pending=True, busy=busy[a.id]) for a in shown]
    if app.prefetch:  # el resto de periodos de todas las cuentas, para que cambiar de filtro sea inmediato
        app.live.prefetch(s.accounts, {k: stats.period_start(k, s.tz) for k, _ in stats.PERIODS}, opener)
    db = dbm.connect(s.db_path)
    try:
        d = stats.query(db, period, s.tz, account)
    finally:
        db.close()

    def link(**kw):
        return stats_href(period, account, order, **kw)

    pills = "<span class='lbl'>Periodo</span>" + "".join(f"<a class='{'on' if k == period else ''}' href='{e(link(period=k))}'>{e(n)}</a>"
                    for k, n in stats.PERIODS)
    accp = f"<span class='lbl'>Cuenta</span><a class='{'' if account else 'on'}' href='{e(link(account=''))}'>Todas</a>" + "".join(
        f"<a class='{'on' if a == account else ''}' href='{e(link(account=a))}'>{e(a)}</a>"
        for a in accounts)
    orderp = "<span class='lbl'>Orden</span>" + "".join(
        f"<a class='{'on' if k == order else ''}' href='{e(link(orden=k))}'>{e(n)}</a>" for k, n in ORDERS)
    ok = [c for c in counts if c.total is not None and not c.error]
    waiting = any(c.pending for c in counts)
    total = sum(c.total for c in ok) if ok else "—"
    tiles = (f"<div class='tile total' title='Cada correo cuenta una vez aunque tenga varias etiquetas'>"
             f"<span>Total con etiqueta</span><b data-total-general>{'…' if waiting else total}</b></div>"
             + "".join(account_tile(c, link(account=c.account)) for c in counts))
    ready = [c for c in counts if not c.pending]
    fetched = (f"<p class='note fetched'>"
               + (f"Leído de Gmail el {e(_when(min(c.fetched_at for c in ready), s))} ({e(s.timezone)}).<br>"
                  if ready else "")
               + f"Se guarda en caché {live.CACHE_SECONDS // 60} minutos.</p>") if counts else ""
    slow = [c.account for c in counts if c.timed_out]
    failed = [c.account for c in counts if c.error and not c.timed_out]
    retry = ""
    if slow or failed:
        why = (f"Gmail no ha respondido a tiempo ({', '.join(slow)})." if slow else "")
        why += (" " if why else "") + (f"No se pudo leer de Gmail ({', '.join(failed)})." if failed else "")
        retry = retry_box(why, link(), "La consulta sigue en segundo plano: si termina, al reintentar "
                          "verás los datos al momento." if slow else "")
    blocks = [account_card(app, s, c, period, account, order) for c in counts]
    # Actividad propia de Roost (data/roost.db): lo que ha etiquetado o etiquetaría.
    cols = [a.id for a in shown]
    series = "".join(
        f"<tr><td>{e(k)}</td>" + "".join(f"<td class='num'>{c.get(a, 0)}</td>" for a in cols)
        + f"<td class='num'><b>{sum(c.values())}</b></td></tr>" for k, c in d["series"])
    by_label = "".join(f"<tr><td>{e(a)}</td><td>{e(lab)}</td><td class='num'>{n}</td></tr>"
                       for a, lab, n, _ in d["by_label"])
    note = ""
    if d["simulated"]:
        note = (f"<p class='note'>{d['simulated']} de estos correos se clasificaron en modo "
                f"simulación y no tienen la etiqueta en Gmail.</p>")
    roost_card = (
        f"<div class='card'><h2>Clasificados por Roost <span class='count'>{d['total']}</span></h2>"
        "<p class='note'>Solo los correos que Roost ha etiquetado (o etiquetaría, en simulación); "
        "los que ya tenían etiqueta tuya no cuentan aquí.</p>" + note
        + (f"<div class='scroll'><table><tr><th>Cuenta</th><th>Etiqueta</th><th>Correos</th></tr>"
           f"{by_label}</table></div>"
           f"<div class='scroll'><table><tr><th>Periodo</th>" + "".join(f"<th>{e(a)}</th>" for a in cols)
           + f"<th>Total</th></tr>{series}</table></div>" if d["total"] else "<p>Sin datos en este periodo.</p>")
        + "</div>")
    mode = ("<span class='mode apply' title='Roost añade etiquetas en Gmail'>Modo apply</span>" if s.apply
            else "<span class='mode sim' title='Roost no cambia nada en Gmail'>Modo simulación</span>")
    body = (f"<div class='title'><h1>Resumen</h1>{mode}</div><div class='filters'><div class='pills'>{pills}</div>"
            f"<div class='pills'>{accp}</div><div class='pills'>{orderp}</div></div>"
            + filter_bar([
                ("Periodo", [(link(period=k), n, k == period) for k, n in stats.PERIODS]),
                ("Cuenta", [(link(account=""), "Todas", not account)]
                 + [(link(account=a), a, a == account) for a in accounts]),
                ("Orden", [(link(orden=k), n, k == order) for k, n in ORDERS])])
            + f"{worker_notice(s, read_health(s))}{retry}{fetched}<div class='tiles'>{tiles}</div>"
            f"<div class='grid'>{''.join(blocks) or '<p>No hay cuentas configuradas.</p>'}</div>"
            f"{roost_card}")
    datos = {
        "periodo": period, "cuenta": account or None, "orden": order, "total": total if ok else None,
        "cuentas": [account_datos(c) for c in counts],
        "roost": {"total": d["total"], "simulados": d["simulated"],
                  "por_etiqueta": [{"cuenta": a, "etiqueta": lab, "correos": n} for a, lab, n, _ in d["by_label"]],
                  "serie": [{"periodo": k, "por_cuenta": dict(c)} for k, c in d["series"]]},
    }
    return body, datos


def account_card(app, s: Settings, c: live.LiveCounts, period: str, account: str, order: str) -> str:
    """Tarjeta de una cuenta en Estadísticas. Si aún se está consultando, la animación de Roost
    dentro y data-api para que app.js la pida y la sustituya en cuanto llegue."""
    if c.pending:
        api = "/api/cuenta?" + urlencode({"account": c.account, "period": period, "orden": order})
        return (f"<div class='card pendiente' data-cuenta='{e(c.account)}' data-api='{e(api)}' "
                f"data-timeout='{app.deadline + 5:g}' aria-busy='true'><h2>{e(c.account)}</h2>"
                "<div class='loader mini' role='status'>"
                "<img class='roost-anim' src='/loader.png' alt='' width='56' height='56'>"
                f"<p>{e(c.busy or 'Consultando Gmail…')}</p></div></div>")
    head = f"<h2>{e(c.account)} <small>leído {e(_when(c.fetched_at, s))}</small></h2>"
    attrs = f"class='card' data-cuenta='{e(c.account)}'"
    if c.error:
        again = (f"<a class='button' href='{e(stats_href(period, account, order))}'>Reintentar</a>"
                 if c.timed_out else "")
        return f"<div {attrs}>{head}<p class='error'>{e(c.error)}</p>{again}</div>"
    if not c.by_label:
        return f"<div {attrs}>{head}<p>Sin correos etiquetados en este periodo.</p></div>"
    if order == "carpetas":
        inner = label_tree(c.account, c.by_label, period, s.fallback_label)
    elif order == "recientes":
        inner = label_table(c.account, c.by_label, period, s.fallback_label, c.latest,
                            lambda iso: datetime.fromisoformat(iso).astimezone(s.tz).strftime("%d/%m %H:%M"))
    else:
        inner = label_table(c.account, c.by_label, period, s.fallback_label)
    return f"<div {attrs}>{head}{inner}</div>"


def account_api(app, s: Settings, vault, q):
    """/api/cuenta: la tarjeta y la casilla de una sola cuenta (las pide app.js una a una)."""
    period, account, order, _ = stats_args(s, q)
    want = q.get("account", [""])[0]
    acc = next((a for a in s.accounts if a.id == want), None)
    if acc is None:
        return "<div class='card'><p class='error'>Cuenta no válida.</p></div>", {"error": "Cuenta no válida."}, {}
    if busy := app.busy(acc.id):  # aún cambiando cosas en Gmail: app.js vuelve a preguntar en unos segundos
        c = live.LiveCounts(acc.id, datetime.now(timezone.utc), pending=True, busy=busy)
        tile = account_tile(c, stats_href(period, account, order, account=c.account))
        return account_card(app, s, c, period, account, order), account_datos(c), {"tile": tile, "ocupada": busy}
    [c] = app.live.get([acc], period, stats.period_start(period, s.tz), app.opener_factory(vault),
                       deadline=app.deadline, latest=order == "recientes")
    tile = account_tile(c, stats_href(period, account, order, account=c.account))
    return account_card(app, s, c, period, account, order), account_datos(c), {"tile": tile}
