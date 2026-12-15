"""Panel web local: estadísticas, asuntos por etiqueta, reglas y alta de cuentas.

Servidor de la biblioteca estándar (sin dependencias). Pensado para LAN o
Tailscale, nunca para Internet: ver docs/seguridad.md.
"""

from __future__ import annotations

import html
import json
import logging
from concurrent.futures import wait
from datetime import datetime, timezone
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from urllib.parse import parse_qs, urlencode, urlparse

from roost import db as dbm
from roost.accounts import AccountError, add_account, normalize_app_password, set_app_password
from roost.classify import validate_label
from roost.config import Account, ConfigError, Settings, load_rules
from roost.jobs import default_opener, to_utc_iso
from roost.vault import Vault, verify_password
from roost.web import live, stats
from roost.web.auth import Sessions, Throttle, ip_allowed

log = logging.getLogger("roost.web")
COOKIE = "roost_session"
MAX_SUBJECTS = 100
MAX_BODY = 4096
SOURCES = {"manual": "manual", "learned": "aprendida"}

SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; img-src 'self'; manifest-src 'self'; "
                               "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

e = html.escape

# Ficheros públicos (también en la página de acceso): ruta -> (fichero en roost.web, tipo).
# Los iconos los genera scripts/iconos.py.
STATIC = {
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/logo.png": ("icons/logo-64.png", "image/png"),
    "/favicon.ico": ("icons/favicon.ico", "image/x-icon"),
    "/favicon-32.png": ("icons/favicon-32.png", "image/png"),
    "/apple-touch-icon.png": ("icons/apple-touch-icon.png", "image/png"),
    "/icon-192.png": ("icons/icon-192.png", "image/png"),
    "/icon-512.png": ("icons/icon-512.png", "image/png"),
    "/icon-maskable-512.png": ("icons/icon-maskable-512.png", "image/png"),
}

MANIFEST = json.dumps({
    "name": "Roost", "short_name": "Roost", "start_url": "/", "display": "standalone",
    "background_color": "#0f1115", "theme_color": "#0f1115",
    "icons": [
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}).encode()

HEAD_ICONS = ("<link rel='icon' href='/favicon.ico' sizes='16x16 32x32 48x48'>"
              "<link rel='icon' type='image/png' sizes='32x32' href='/favicon-32.png'>"
              "<link rel='apple-touch-icon' href='/apple-touch-icon.png'>"
              "<link rel='manifest' href='/manifest.webmanifest'>"
              "<meta name='theme-color' content='#0f1115'>")


# Animación de carga: el logo de Roost (nido, pájaro y sobre) en SVG, animado con CSS
# (style.css). Va en línea porque la CSP no deja que un SVG externo lleve estilos propios.
LOADER = (
    "<div class='loader' role='status'>"
    "<svg class='roost-anim' viewBox='0 0 512 512' width='120' height='120' aria-hidden='true'>"
    "<g class='bird'>"
    "<path class='body' d='M398 152L432 162L402 178C398 240 360 285 300 300C240 315 180 305 128 298"
    "C175 282 215 255 232 215C250 165 285 118 330 116C362 114 388 130 398 152Z'/>"
    "<g transform='translate(192 192) rotate(33)'><g class='env'>"
    "<rect x='-80' y='-55' width='160' height='110' rx='10'/>"
    "<path d='M-80 -55L0 12L80 -55M-80 55L-16 2M80 55L16 2'/></g></g>"
    "</g>"
    "<path class='nest' d='M70 255C85 350 165 412 256 412C347 412 427 350 442 255"
    "C400 312 330 338 256 338C182 338 112 312 70 255Z'/>"
    "</svg>"
    "<p>Consultando Gmail<span class='dots'><i>.</i><i>.</i><i>.</i></span></p></div>")


NAV = (("/", "Estadísticas"), ("/rules", "Reglas"), ("/accounts", "Cuentas"))


def page_open(title: str, csrf: str | None = None, active: str = "") -> str:
    """Todo lo que va antes del contenido: cabecera HTML y barra de navegación.
    `active`: ruta de la sección actual, que se resalta en la barra."""
    nav = ""
    if csrf:
        links = "".join(f"<a href='{href}'{' aria-current=page' if href == active else ''}>{text}</a>"
                        for href, text in NAV)
        nav = (f"<nav>{links}"
               f"<form method='post' action='/logout'><input type='hidden' name='csrf' value='{e(csrf)}'>"
               f"<button>Salir</button></form></nav>")
    return (f"<!DOCTYPE html><html lang='es'><head><meta charset='utf-8'>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{e(title)} · Roost</title><link rel='stylesheet' href='/style.css'>{HEAD_ICONS}</head>"
            f"<body><div class='wrap'><header><a class='brand' href='/'>"
            f"<img class='logo' src='/logo.png' alt='' width='34' height='34'><b>Roost</b></a>{nav}</header>")


PAGE_CLOSE = "</div></body></html>"


def page(title: str, body: str, csrf: str | None = None, active: str = "") -> str:
    return f"{page_open(title, csrf, active)}{body}{PAGE_CLOSE}"


def retry_box(text: str, href: str, hint: str = "") -> str:
    """Aviso de que Gmail no ha respondido, con botón para volver a cargar la página."""
    hint = f"<p class='note'>{e(hint)}</p>" if hint else ""
    return (f"<div class='card retry'><p class='error'>{e(text)}</p>{hint}"
            f"<a class='button' href='{e(href)}'>Reintentar</a></div>")


class App:
    def __init__(self, settings_loader, opener_factory=None):
        self.load_settings = settings_loader
        self.opener_factory = opener_factory or (lambda vault: default_opener(vault, timeout=live.IMAP_TIMEOUT))
        self.deadline = live.DEADLINE_SECONDS  # lo más que una página espera a Gmail
        self.throttle = Throttle()
        self.live = live.LiveStats()

    def context(self):
        s: Settings = self.load_settings()
        vault = Vault(s.config_dir)
        return s, vault, Sessions(vault.session_secret(), s.web_session_hours)


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "Roost"
        sys_version = ""

        def log_message(self, fmt, *args):  # sin query strings en los logs
            log.info("%s %s %s", self.client_address[0], self.command, urlparse(self.path).path)

        # ----- utilidades -----
        def send(self, code: int, body: str | bytes, ctype="text/html; charset=utf-8", headers=None):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            for k, v in {**SECURITY_HEADERS, **(headers or {})}.items():
                self.send_header(k, v)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def stream(self, title: str, csrf: str, render, active: str = "/"):
            """Página que espera a Gmail: envía ya la cabecera y la animación de carga, y el
            contenido cuando `render()` termina. Sin JavaScript (la CSP no lo permite): la
            animación se oculta con CSS en cuanto llega el contenido detrás de ella.
            Sin Content-Length; HTTP/1.0 cierra la conexión al terminar."""
            self.send_response(200)
            for k, v in SECURITY_HEADERS.items():
                self.send_header(k, v)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            if self.command == "HEAD":
                return
            try:
                self.wfile.write((page_open(title, csrf, active) + LOADER).encode())
                self.wfile.flush()
                try:
                    body = render()
                except Exception:
                    log.exception("Error al preparar %s", urlparse(self.path).path)
                    body = "<p class='error'>Error inesperado. Revisa los logs.</p>"
                self.wfile.write(f"<main>{body}</main>{PAGE_CLOSE}".encode())
            except (BrokenPipeError, ConnectionResetError):
                pass  # la persona cerró la página antes de que llegaran los datos

        def redirect(self, to: str, headers=None):
            self.send(303, "", headers={"Location": to, **(headers or {})})

        def cookie(self) -> str | None:
            c = cookies.SimpleCookie(self.headers.get("Cookie", ""))
            return c[COOKIE].value if COOKIE in c else None

        def form(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                return {}
            return {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode(errors="replace")).items()}

        def guard(self):
            """Devuelve (settings, vault, sessions, nonce) o None si ya respondió."""
            try:
                s, vault, sess = app.context()
            except Exception as ex:
                log.error("Configuración: %s", ex)
                self.send(500, page("Error", "<p>Error de configuración. Revisa los logs.</p>"))
                return None
            if not ip_allowed(self.client_address[0], s.web_allowed_networks):
                self.send(403, "Prohibido", "text/plain; charset=utf-8")
                return None
            return s, vault, sess, sess.verify(self.cookie())

        # ----- rutas -----
        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            url = urlparse(self.path)
            if url.path in STATIC:
                name, ctype = STATIC[url.path]
                data = resources.files("roost.web").joinpath(name).read_bytes()
                return self.send(200, data, ctype, headers={"Cache-Control": "max-age=3600"})
            if url.path == "/manifest.webmanifest":
                return self.send(200, MANIFEST, "application/manifest+json",
                                 headers={"Cache-Control": "max-age=3600"})
            g = self.guard()
            if not g:
                return
            s, vault, sess, nonce = g
            if url.path == "/login":
                return self.send(200, self.login_page(vault))
            if not nonce:
                return self.redirect("/login")
            q = parse_qs(url.query)
            csrf = sess.csrf(nonce)
            if url.path == "/":
                return self.stream("Estadísticas", csrf, lambda: self.stats_page(s, vault, q))
            if url.path == "/label":
                return self.label_page(s, vault, q, csrf)
            if url.path == "/rules":
                return self.send(200, self.rules_page(s, csrf))
            if url.path == "/accounts":
                return self.send(200, self.accounts_page(s, vault, csrf))
            self.send(404, page("No encontrado", "<div class='card'><h1>No encontrado</h1>"
                                "<p>Esta página no existe.</p><a class='button' href='/'>Ir a Estadísticas</a></div>", csrf))

        def do_POST(self):
            g = self.guard()
            if not g:
                return
            s, vault, sess, nonce = g
            path = urlparse(self.path).path
            f = self.form()
            if path == "/login":
                ip = self.client_address[0]
                if app.throttle.blocked(ip):
                    return self.send(429, self.login_page(vault, "Demasiados intentos. Espera unos minutos."))
                if verify_password(f.get("password", ""), vault.get("web.password_hash")):
                    app.throttle.reset(ip)
                    ck = (f"{COOKIE}={sess.issue()}; HttpOnly; SameSite=Strict; Path=/; "
                          f"Max-Age={s.web_session_hours * 3600}")
                    return self.redirect("/", {"Set-Cookie": ck})
                app.throttle.fail(ip)
                log.warning("Inicio de sesión fallido desde %s", ip)
                return self.send(401, self.login_page(vault, "Contraseña incorrecta."))
            if path == "/logout":
                if nonce and sess.check_csrf(nonce, f.get("csrf")):
                    return self.redirect("/login", {"Set-Cookie": f"{COOKIE}=; HttpOnly; SameSite=Strict; "
                                                                  f"Path=/; Max-Age=0"})
                return self.send(403, "CSRF", "text/plain; charset=utf-8")
            if path == "/accounts":
                if not nonce:
                    return self.redirect("/login")
                if not sess.check_csrf(nonce, f.get("csrf")):
                    return self.send(403, "CSRF", "text/plain; charset=utf-8")
                return self.accounts_post(s, vault, f, sess.csrf(nonce))
            self.send(404, "No encontrado", "text/plain; charset=utf-8")

        def accounts_post(self, s: Settings, vault, f: dict, csrf: str):
            """Alta de cuenta o cambio de contraseña. Exige de nuevo la contraseña del panel."""
            ip = self.client_address[0]
            action = f.get("action")
            if app.throttle.blocked(ip):
                return self.send(429, self.accounts_page(s, vault, csrf, err="Demasiados intentos. Espera unos minutos.",
                                                         where=action))
            if not verify_password(f.get("panel_password", ""), vault.get("web.password_hash")):
                app.throttle.fail(ip)
                log.warning("Contraseña del panel incorrecta al gestionar cuentas desde %s", ip)
                return self.send(401, self.accounts_page(s, vault, csrf, err="Contraseña del panel incorrecta.",
                                                         where=action))
            app.throttle.reset(ip)
            account_id = f.get("account", "").strip()
            try:
                pw, warn = normalize_app_password(f.get("app_password", ""))
                if action == "add":
                    email = f.get("email", "").strip()
                    add_account(s, account_id, email)
                    acc = Account(account_id, email)
                    done = f"Cuenta {account_id} añadida."
                elif action == "password":
                    acc = s.account(account_id)
                    done = f"Contraseña de {account_id} cambiada."
                else:
                    raise AccountError("Acción no válida")
                set_app_password(vault, acc.id, pw)
            except (AccountError, ConfigError) as ex:
                return self.send(400, self.accounts_page(s, vault, csrf, err=str(ex), where=action))
            log.info("Cuenta %s: %s desde el panel", acc.id, "alta" if action == "add" else "contraseña cambiada")
            try:
                with app.opener_factory(vault)(acc) as g:
                    n = len(g.list_labels())
                msg, err = f"{done} Conexión con Gmail correcta ({n} etiquetas/carpetas).", warn
            except Exception as ex:
                log.error("Prueba de conexión de %s: %s", acc.id, ex)
                msg = done
                err = " ".join(x for x in (warn, "La conexión con Gmail ha fallado: revisa la contraseña de "
                                           "aplicación y que IMAP esté activado en Gmail.") if x)
            return self.send(200, self.accounts_page(app.load_settings(), vault, csrf, msg=msg, err=err,
                                                     where=action))

        # ----- páginas -----
        def login_page(self, vault, error=""):
            if not vault.get("web.password_hash"):
                return page("Configurar", "<div class='card'><p>El panel no tiene contraseña. "
                            "Ejecuta <code>roost panel-password</code> en el servidor.</p></div>")
            err = f"<p class='error'>{e(error)}</p>" if error else ""
            return page("Entrar", "<div class='card login'><img class='big-logo' src='/icon-192.png' alt=''>"
                        f"<h1>Entrar</h1><p class='note'>Panel de tu clasificador de correo</p>{err}"
                        "<form method='post' action='/login'>"
                        "<input type='password' name='password' autocomplete='current-password' autofocus required>"
                        "<button>Entrar</button></form></div>")

        def stats_page(self, s: Settings, vault, q):
            period = q.get("period", ["30d"])[0]
            period = period if period in stats.PERIOD_KEYS else "30d"
            accounts = [a.id for a in s.accounts]
            account = q.get("account", [""])[0]
            account = account if account in accounts else ""
            shown = [a for a in s.accounts if not account or a.id == account]
            counts = app.live.get(shown, period, stats.period_start(period, s.tz), app.opener_factory(vault),
                                  deadline=app.deadline)
            db = dbm.connect(s.db_path)
            try:
                d = stats.query(db, period, s.tz, account)
            finally:
                db.close()

            def link(**kw):
                p = {"period": period, "account": account, **kw}
                return "/?" + urlencode({k: v for k, v in p.items() if v})

            def when(dt):
                return dt.astimezone(s.tz).strftime("%d/%m/%Y %H:%M:%S")

            pills = "<span class='lbl'>Periodo</span>" + "".join(f"<a class='{'on' if k == period else ''}' href='{e(link(period=k))}'>{e(n)}</a>"
                            for k, n in stats.PERIODS)
            accp = f"<span class='lbl'>Cuenta</span><a class='{'' if account else 'on'}' href='{e(link(account=''))}'>Todas</a>" + "".join(
                f"<a class='{'on' if a == account else ''}' href='{e(link(account=a))}'>{e(a)}</a>"
                for a in accounts)
            ok = [c for c in counts if c.total is not None and not c.error]
            total = sum(c.total for c in ok) if ok else "—"
            tiles = f"<div class='tile total'><span>Total con etiqueta</span><b>{total}</b></div>" + "".join(
                f"<a class='tile' href='{e(link(account=c.account))}' title='Ver solo {e(c.account)}'>"
                f"<span>{e(c.account)}</span><b>{'—' if c.total is None else c.total}</b></a>"
                for c in counts)
            fetched = (f"<p class='note'>Leído de Gmail el {e(when(min(c.fetched_at for c in counts)))} "
                       f"({e(s.timezone)}). Se guarda en caché {live.CACHE_SECONDS // 60} minutos. "
                       f"El total cuenta cada correo una vez aunque tenga varias etiquetas.</p>") if counts else ""
            slow = [c.account for c in counts if c.timed_out]
            failed = [c.account for c in counts if c.error and not c.timed_out]
            retry = ""
            if slow or failed:
                why = (f"Gmail no ha respondido a tiempo ({', '.join(slow)})." if slow else "")
                why += (" " if why else "") + (f"No se pudo leer de Gmail ({', '.join(failed)})." if failed else "")
                retry = retry_box(why, link(), "La consulta sigue en segundo plano: si termina, al reintentar "
                                  "verás los datos al momento." if slow else "")
            blocks = []
            for c in counts:
                head = f"<h2>{e(c.account)} <small>leído {e(when(c.fetched_at))}</small></h2>"
                if c.error:
                    blocks.append(f"<div class='card'>{head}<p class='error'>{e(c.error)}</p></div>")
                    continue
                if not c.by_label:
                    blocks.append(f"<div class='card'>{head}<p>Sin correos etiquetados en este periodo.</p></div>")
                    continue
                top = c.by_label[0][1]
                trs = "".join(
                    f"<tr><td><a href='{e('/label?' + urlencode({'account': c.account, 'label': lab, 'period': period}))}'>"
                    f"{e(lab)}</a></td><td class='num'>{n}</td>"
                    f"<td class='bar'><meter min='0' max='{top}' value='{n}'></meter></td></tr>"
                    for lab, n in c.by_label)
                blocks.append(f"<div class='card'>{head}<table>{trs}</table></div>")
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
            body = (f"<div class='title'><h1>Estadísticas</h1>{mode}</div><div class='filters'><div class='pills'>{pills}</div>"
                    f"<div class='pills'>{accp}</div></div>"
                    f"{retry}{fetched}<div class='tiles'>{tiles}</div>"
                    f"<div class='grid'>{''.join(blocks) or '<p>No hay cuentas configuradas.</p>'}</div>"
                    f"{roost_card}")
            return body

        def label_page(self, s: Settings, vault, q, csrf):
            account = q.get("account", [""])[0]
            label = q.get("label", [""])[0][:200]
            period = q.get("period", ["30d"])[0]
            period = period if period in stats.PERIOD_KEYS else "30d"
            back = "<a class='back' href='/?" + e(urlencode({"period": period})) + "'>← Volver</a>"
            try:
                acc = s.account(account)
                validate_label(label)
            except Exception:
                return self.send(200, page("Error", back + "<p>Cuenta o etiqueta no válidas.</p>", csrf, "/"))
            self.stream(label, csrf, lambda: back + self.subjects(s, vault, acc, label, period))

        def subjects(self, s: Settings, vault, acc: Account, label: str, period: str) -> str:
            start = stats.period_start(period, s.tz)
            here = "/label?" + urlencode({"account": acc.id, "label": label, "period": period})

            def read():
                with app.opener_factory(vault)(acc) as g:
                    if not g.select(label, readonly=True):
                        raise RuntimeError("esa etiqueta no existe en Gmail")
                    crit = ["SINCE", start.strftime("%d-%b-%Y")] if start else ["ALL"]
                    uids = g.search(*crit)
                    return len(uids), g.fetch(uids[-MAX_SUBJECTS:], with_subject=True)

            fut = live.in_background(read)
            wait([fut], timeout=app.deadline)
            if not fut.done():  # sigue en segundo plano hasta el timeout de socket; nadie lo espera
                log.error("Asuntos de %s/%s: Gmail no respondió en %s s", acc.id, label, app.deadline)
                return f"<h1>{e(label)}</h1>" + retry_box(live.timeout_error(app.deadline), here)
            try:
                total, msgs = fut.result()
            except Exception as ex:
                log.error("Asuntos de %s/%s: %s", acc.id, label, ex)
                return f"<h1>{e(label)}</h1>" + retry_box("No se pudo leer la etiqueta en Gmail.", here)
            if start:
                cutoff = start.astimezone(timezone.utc).isoformat(timespec="seconds")
                msgs = [m for m in msgs if to_utc_iso(m.date) >= cutoff]
            msgs.sort(key=lambda m: int(m.uid), reverse=True)
            rows = "".join(
                f"<tr><td class='date'>{e(_fmt(m.date, s))}</td><td class='from'>{e(m.sender_display)}</td>"
                f"<td class='subject'>{e(m.subject or '(sin asunto)')}</td></tr>" for m in msgs)
            pills = "".join(
                f"<a class='{'on' if k == period else ''}' "
                f"href='{e('/label?' + urlencode({'account': acc.id, 'label': label, 'period': k}))}'>{e(n)}</a>"
                for k, n in stats.PERIODS)
            return (f"<h1>{e(label)}</h1><div class='filters'><div class='pills'>{pills}</div></div>"
                    f"<p class='note'>{e(acc.id)} · {e(dict(stats.PERIODS)[period])} · "
                    f"mostrando {len(msgs)} de {total} (leído ahora de Gmail, no se guarda)</p>"
                    f"<div class='card'><div class='scroll'><table class='stack subjects'><tr><th>Fecha</th><th>Remitente</th>"
                    f"<th>Asunto</th></tr>{rows}</table></div></div>")

        def rules_page(self, s: Settings, csrf):
            parts = ["<h1>Reglas</h1><p class='note'>Solo lectura. Se editan en config/rules/ "
                     "y con <code>roost learn --apply</code>. Las manuales mandan sobre las aprendidas.</p>"]
            for a in s.accounts:
                try:
                    rules = load_rules(s, a.id)
                except Exception as ex:
                    parts.append(f"<div class='card'><h2>{e(a.id)}</h2><p class='error'>{e(str(ex))}</p></div>")
                    continue
                manual = sum(r.source == "manual" for r in rules)
                rows = "".join(f"<tr><td><span class='badge {e(r.source)}'>{e(SOURCES.get(r.source, r.source))}</span></td>"
                               f"<td>{e(r.kind)}</td><td class='value'><code class='value'>{e(r.value)}</code></td>"
                               f"<td class='label'><span class='chip'>{e(r.label)}</span></td></tr>" for r in rules)
                table = (f"<div class='scroll'><table class='stack rules'><tr><th>Origen</th><th>Tipo</th><th>Valor</th>"
                         f"<th>Etiqueta</th></tr>{rows}</table></div>" if rules else "<p class='note'>Sin reglas.</p>")
                parts.append(f"<div class='card'><h2>{e(a.id)} <span class='count'>{len(rules)}</span>"
                             f"<small>manuales: {manual} · aprendidas: {len(rules) - manual}</small></h2>{table}</div>")
            return page("Reglas", "".join(parts), csrf, active="/rules")

        def accounts_page(self, s: Settings, vault, csrf, msg="", err="", where=None):
            """`where`: formulario que se envió ("add" o "password"); su mensaje va debajo de él."""
            def field(fid, text, control):
                return f"<div class='field'><label for='{fid}'>{e(text)}</label>{control}</div>"

            def notice(form):
                if where != form:
                    return ""
                return ((f"<p class='msg ok'>{e(msg)}</p>" if msg else "")
                        + (f"<p class='msg error'>{e(err)}</p>" if err else ""))

            def form(name, title, fields, button):
                return (f"<div class='card'><h2>{e(title)}</h2><form class='form' method='post' action='/accounts'>"
                        f"<input type='hidden' name='csrf' value='{e(csrf)}'>"
                        f"<input type='hidden' name='action' value='{name}'>{fields}"
                        f"<button>{e(button)}</button></form>{notice(name)}</div>")

            def secrets(prefix):
                return (field(f"{prefix}-app", "Contraseña de aplicación (16 letras)",
                              f"<input id='{prefix}-app' type='password' name='app_password' autocomplete='off' required>")
                        + field(f"{prefix}-panel", "Contraseña del panel",
                                f"<input id='{prefix}-panel' type='password' name='panel_password' "
                                f"autocomplete='current-password' required>"))

            rows = "".join(
                f"<tr><td>{e(a.id)}</td><td>{e(a.email)}</td><td>"
                + ("<span class='badge yes'>sí</span>" if vault.get(Vault.app_password_key(a.id))
                   else "<span class='badge no'>NO</span>") + "</td></tr>"
                for a in s.accounts)
            options = "".join(f"<option value='{e(a.id)}'>{e(a.id)} · {e(a.email)}</option>" for a in s.accounts)
            add = form("add", "Añadir cuenta",
                       field("add-id", "Id (minúsculas, números, - y _)",
                             "<input id='add-id' name='account' pattern='[a-z0-9][a-z0-9_\\-]{0,31}' required>")
                       + field("add-email", "Correo de Gmail",
                               "<input id='add-email' type='email' name='email' required>")
                       + secrets("add"), "Añadir y probar conexión")
            change = form("password", "Cambiar contraseña de aplicación",
                          field("pw-account", "Cuenta", f"<select id='pw-account' name='account'>{options}</select>")
                          + secrets("pw"), "Guardar y probar conexión") if s.accounts else ""
            loose = "" if where in ("add", "password") else notice(where)
            body = (
                "<h1>Cuentas</h1>" + loose
                + "<p class='note'>Crea la contraseña de aplicación en "
                "<a href='https://myaccount.google.com/apppasswords' rel='noreferrer'>myaccount.google.com/apppasswords</a> "
                "(necesita la verificación en dos pasos) y activa IMAP en Gmail. Se guarda cifrada. "
                "Hazlo conectado por Tailscale: por la LAN sin Tailscale viaja sin cifrar.</p>"
                "<div class='card'><div class='scroll'><table class='striped'>"
                "<thead><tr><th>Id</th><th>Correo</th><th>Contraseña</th></tr></thead>"
                f"<tbody>{rows}</tbody></table></div></div>"
                f"<div class='grid two'>{add}{change}</div>"
                "<p class='note'>Las cuentas nuevas empiezan sin reglas: aprende las suyas con "
                "<code>roost learn --apply</code> antes de usar el modo <code>apply</code>.</p>")
            return page("Cuentas", body, csrf, active="/accounts")

    return Handler


def _fmt(date_header: str, s: Settings) -> str:
    try:
        return datetime.fromisoformat(to_utc_iso(date_header)).astimezone(s.tz).strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return ""


def serve(s: Settings, host: str = "0.0.0.0") -> int:
    from roost.config import load_settings
    app = App(lambda: load_settings(s.base_dir))
    httpd = ThreadingHTTPServer((host, s.web_port), make_handler(app))
    httpd.daemon_threads = True
    log.info("Panel en http://%s:%d (redes permitidas: %s)", host, s.web_port, ", ".join(s.web_allowed_networks))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0
