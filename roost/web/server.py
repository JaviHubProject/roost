"""Panel web local: estadísticas, asuntos por etiqueta, reglas y alta de cuentas.

Servidor de la biblioteca estándar (sin dependencias). Pensado para LAN o
Tailscale, nunca para Internet: ver docs/seguridad.md.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import re
from concurrent.futures import wait
from datetime import datetime, timezone
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from urllib.parse import parse_qs, quote, urlencode, urlparse

from roost import db as dbm
from roost.accounts import AccountError, add_account, normalize_app_password, set_app_password
from roost.classify import validate_label
from roost.config import Account, ConfigError, Settings, load_rules
from roost.jobs import default_opener, to_utc_iso
from roost.backfill import Backfill, BackfillQueue, valid_sender
from roost.review import MAX_MOVE, ReviewError, add_sender_rule, move, reclassify, target_labels
from roost.vault import Vault, verify_password
from roost.web import live, stats
from roost.web.auth import Sessions, Throttle, ip_allowed

log = logging.getLogger("roost.web")
COOKIE = "roost_session"
MAX_SUBJECTS = 100
DEFAULT_PERIOD = "24h"  # lo que se ve al entrar: lo más ligero; el resto de periodos se precarga
# Orden de las etiquetas en Estadísticas; el primero es el de por defecto.
ORDERS = (("carpetas", "Carpetas"), ("cantidad", "Cantidad"), ("recientes", "Más reciente"))
MAIL_ORDERS = (("recientes", "Más recientes"), ("antiguos", "Más antiguos"),
               ("remitente", "Remitente"), ("asunto", "Asunto"))  # correos en la lista de una etiqueta
MAX_BODY = 16384  # holgado para mover hasta MAX_MOVE correos de una vez
SOURCES = {"manual": "manual", "learned": "aprendida"}

SECURITY_HEADERS = {
    # script-src y connect-src: solo /app.js, que pide los datos de Gmail a /api/*. Nada en línea.
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; connect-src 'self'; style-src 'self'; "
                               "img-src 'self'; manifest-src 'self'; "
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
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/logo.png": ("icons/loader-160.png", "image/png"),  # cabecera: el pájaro blanco, sin fondo
    "/loader.png": ("icons/loader-160.png", "image/png"),
    "/favicon.ico": ("icons/favicon.ico", "image/x-icon"),
    "/favicon-32.png": ("icons/favicon-32.png", "image/png"),
    "/apple-touch-icon.png": ("icons/apple-touch-icon.png", "image/png"),
    "/icon-192.png": ("icons/icon-192.png", "image/png"),
    "/icon-512.png": ("icons/icon-512.png", "image/png"),
    "/icon-maskable-512.png": ("icons/icon-maskable-512.png", "image/png"),
}



def _asset_version(name: str) -> str:
    """Huella del contenido: la URL cambia con cada versión del fichero, así el navegador nunca
    combina el HTML nuevo con un style.css o app.js viejos de su caché."""
    return hashlib.sha256(resources.files("roost.web").joinpath(name).read_bytes()).hexdigest()[:12]


ASSETS = {name: f"/{name}?v={_asset_version(name)}" for name in ("style.css", "app.js")}

MANIFEST = json.dumps({
    "name": "Roost", "short_name": "Roost", "start_url": "/", "display": "standalone",
    "background_color": "#06080D", "theme_color": "#06080D",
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
              "<meta name='theme-color' content='#06080D'>")


# Animación de carga: el icono de Roost (RoostIco.png, ver scripts/iconos.py) animado con CSS
# (style.css). La página sale con ella al momento; /app.js pide los datos y la sustituye.
LOADER = (
    "<div class='loader' role='status'>"
    "<img class='roost-anim' src='/loader.png' alt='' width='80' height='80'>"
    "<p>Consultando Gmail…</p></div>")

NOSCRIPT = ("<noscript><div class='card'><p class='error'>Esta página necesita JavaScript para leer los "
            "datos de Gmail.</p></div></noscript>")


# Segundo interruptor de «Crear regla»: solo se ve con ese marcado (CSS) y solo cuenta con él (servidor).
PAST_SWITCH = ("<label class='switch pasados'><input type='checkbox' name='pasados' value='1'>"
               "<span class='track' aria-hidden='true'></span>"
               "<span>Aplicar también a sus correos anteriores</span></label>")


NAV = (("/", "Estadísticas"), ("/rules", "Reglas"), ("/accounts", "Cuentas"))


def page_open(title: str, csrf: str | None = None, active: str = "") -> str:
    """Todo lo que va antes del contenido: cabecera HTML y barra de navegación.
    `active`: ruta de la sección actual, que se resalta en la barra."""
    nav = ""
    if csrf:
        links = "".join(f"<a href='{href}'{' aria-current=page' if href == active else ''}>{text}</a>"
                        for href, text in NAV)
        nav = (f"<nav>{links}"
               f"<form method='post' action='/logout' data-cargando='Saliendo…'><input type='hidden' name='csrf' value='{e(csrf)}'>"
               f"<button>Salir</button></form></nav>")
    return (f"<!DOCTYPE html><html lang='es'><head><meta charset='utf-8'>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{e(title)} · Roost</title><link rel='stylesheet' href='{ASSETS['style.css']}'>{HEAD_ICONS}</head>"
            f"<body><div class='wrap'><header><a class='brand' href='/'>"
            f"<img class='logo' src='/logo.png' alt='' width='34' height='28'><b>Roost</b></a>{nav}</header>")


# app.js va en todas las páginas: carga los datos de las que esperan a Gmail y, al enviar un
# formulario, tapa la pantalla con la animación de carga hasta que llega la respuesta.
PAGE_CLOSE = f"<script src='{ASSETS['app.js']}'></script></div></body></html>"


def page(title: str, body: str, csrf: str | None = None, active: str = "") -> str:
    return f"{page_open(title, csrf, active)}{body}{PAGE_CLOSE}"


def retry_box(text: str, href: str, hint: str = "") -> str:
    """Aviso de que Gmail no ha respondido, con botón para volver a cargar la página."""
    hint = f"<p class='note'>{e(hint)}</p>" if hint else ""
    return (f"<div class='card retry'><p class='error'>{e(text)}</p>{hint}"
            f"<a class='button' href='{e(href)}'>Reintentar</a></div>")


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


ACCOUNT_ORDER_KEY = "panel.account_order"  # en la tabla meta de data/roost.db: "id1,id2,..."


def order_accounts(s: Settings) -> Settings:
    """Pone s.accounts en el orden que eligió la persona en «Cuentas» (las que no estén en ese
    orden, al final y en el de config/roost.toml). Solo para el panel: no toca la configuración."""
    if len(s.accounts) < 2 or not s.db_path.exists():
        return s
    db = dbm.connect(s.db_path)
    try:
        saved = (dbm.get_meta(db, ACCOUNT_ORDER_KEY) or "").split(",")
    finally:
        db.close()
    rank = {aid: i for i, aid in enumerate(x for x in saved if x)}
    s.accounts = sorted(s.accounts, key=lambda a: rank.get(a.id, len(rank)))  # sorted es estable
    return s


def move_account(s: Settings, account_id: str, step: int) -> bool:
    """Sube (step=-1) o baja (+1) una cuenta en el orden del panel y lo guarda. False si no se movió."""
    ids = [a.id for a in s.accounts]  # ya ordenadas por order_accounts
    if account_id not in ids:
        return False
    i = ids.index(account_id)
    j = i + step
    if not 0 <= j < len(ids):
        return False
    ids[i], ids[j] = ids[j], ids[i]
    db = dbm.connect(s.db_path)
    try:
        dbm.set_meta(db, ACCOUNT_ORDER_KEY, ",".join(ids))
        db.commit()
    finally:
        db.close()
    return True


def filter_bar(groups) -> str:
    """Filtros en una sola fila de menús desplegables, para el móvil (en escritorio se ven las píldoras).
    Son menús propios con el estilo de cristal del panel, no el selector del sistema: un <details> por
    grupo con enlaces normales, así que funcionan sin JavaScript (app.js solo cierra los demás al abrir
    uno y lo cierra al tocar fuera). `groups`: [(título, [(href, texto, activo)])]."""
    menus = ""
    cur = " aria-current='true'"  # fuera del f-string: 3.11 no admite comillas ni \ dentro de {…}
    for title, items in groups:
        current = next((t for _, t, on in items if on), items[0][1])
        links = "".join(f"<a href='{e(h)}'{cur if on else ''}>{e(t)}</a>" for h, t, on in items)
        menus += (f"<details class='dd'><summary><span class='lbl'>{e(title)}</span>"
                  f"<span class='val'>{e(current)}</span></summary>"
                  f"<div class='menu' role='group' aria-label='{e(title)}'>{links}</div></details>")
    # <div> y no <nav>: las reglas de «nav» (menú principal) le pondrían overflow y recortarían el menú.
    return f"<div class='filterbar n{len(groups)}' role='group' aria-label='Filtros'>{menus}</div>"


def gmail_link(email: str, msgid: str) -> str:
    """Enlace para abrir un correo en Gmail: ?authuser=<cuenta> elige la cuenta y #all/<X-GM-MSGID en
    hexadecimal> abre ese correo. No se usa /mail/u/<cuenta>/: si esa cuenta no tiene la sesión
    abierta en el navegador, Gmail da «Temporary Error (404)» en vez de pedir entrar; con authuser
    enseña el selector de cuentas. En el móvil lo abre la app de Gmail si el sistema le deja abrir
    los enlaces de mail.google.com; si no, el navegador. '' si falta el id."""
    if not msgid.isdigit():
        return ""
    return f"https://mail.google.com/mail/?authuser={quote(email, safe='@')}#all/{int(msgid):x}"


GMAIL_ANDROID = "com.google.android.gm"


def gmail_app_link(message_id: str, fallback: str) -> str:
    """Enlace de Android (intent:) que pide a la app de Gmail buscar este correo por su Message-ID
    (rfc822msgid: da solo ese correo). Si la app no acepta la búsqueda, Chrome abre `fallback` (el
    enlace web). La app busca en la cuenta que tenga elegida. '' si falta el Message-ID."""
    if not message_id or any(ch in message_id for ch in " ;\r\n"):
        return ""
    return ("intent:#Intent;action=android.intent.action.SEARCH;"
            f"package={GMAIL_ANDROID};S.query={quote('rfc822msgid:' + message_id, safe='')};"
            f"S.browser_fallback_url={quote(fallback, safe='')};end")


def _gmail_attrs(email: str, m) -> str:
    """href (enlace web) y data-app (app.js lo usa en Android) para abrir el correo `m` en Gmail."""
    href = gmail_link(email, m.msgid)
    if not href:
        return ""
    app_link = gmail_app_link(getattr(m, "message_id", ""), href)
    return f"href='{e(href)}'" + (f" data-app='{e(app_link)}'" if app_link else "")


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


class App:
    def __init__(self, settings_loader, opener_factory=None, prefetch=True):
        self.load_settings = settings_loader
        self.opener_factory = opener_factory or (lambda vault: default_opener(vault, timeout=live.IMAP_TIMEOUT))
        self.deadline = live.DEADLINE_SECONDS  # lo más que una página espera a Gmail
        self.throttle = Throttle()
        self.live = live.LiveStats()
        self.prefetch = prefetch  # precargar el resto de periodos al abrir Estadísticas
        # Reglas aplicadas a correos anteriores, en segundo plano; al terminar, las cifras cambian.
        self.backfill = BackfillQueue(on_done=lambda job: self.live.forget(job.account))

    def queue_backfill(self, vault, acc: Account, senders, label: str, remove: str) -> int:
        """Encola aplicar la regla `label` a los correos anteriores de cada remitente. Devuelve cuántos."""
        n = 0
        for sender in dict.fromkeys(x for x in senders if valid_sender(x)):
            self.backfill.add(Backfill(acc.id, sender, label, remove), lambda: self.opener_factory(vault)(acc))
            n += 1
        return n

    def context(self):
        s: Settings = order_accounts(self.load_settings())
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

        def loading(self, title: str, csrf: str, api: str, active: str = "/", before: str = "") -> None:
            """Página que espera a Gmail: sale al momento con la cabecera, el menú y la animación.
            /app.js pide los datos a `api` (JSON) y los pone en <main>; si Gmail tarda más de
            `app.deadline`, el servidor responde con el aviso de Reintentar y, si ni eso llega a
            tiempo, app.js lo pone por su cuenta."""
            wait_s = f"{app.deadline + 5:g}"
            body = (f"{before}{LOADER}<main id='contenido' data-api='{e(api)}' data-timeout='{wait_s}'></main>"
                    f"{NOSCRIPT}")
            self.send(200, page(title, body, csrf, active))

        def api(self, render) -> None:
            """Respuesta JSON de /api/*: {"html": fragmento listo para <main>, "datos": lo mismo en
            datos}. Los errores de Gmail van dentro (con su aviso de Reintentar); un fallo
            inesperado responde 500 y app.js enseña el aviso."""
            try:
                html_, datos = render()
            except Exception:
                log.exception("Error al preparar %s", urlparse(self.path).path)
                return self.json(500, {"error": "Error inesperado. Revisa los registros del panel."})
            self.json(200, {"html": html_, "datos": datos})

        def json(self, code: int, obj) -> None:
            self.send(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

        def redirect(self, to: str, headers=None):
            self.send(303, "", headers={"Location": to, **(headers or {})})

        def cookie(self) -> str | None:
            c = cookies.SimpleCookie(self.headers.get("Cookie", ""))
            return c[COOKIE].value if COOKIE in c else None

        def form(self) -> dict:
            """Primer valor de cada campo. Todos los valores (casillas repetidas) quedan en self.form_all."""
            self.form_all: dict[str, list[str]] = {}
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                return {}
            self.form_all = parse_qs(self.rfile.read(n).decode(errors="replace"))
            return {k: v[0] for k, v in self.form_all.items()}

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
                # Con la huella correcta (?v=) el fichero no cambia nunca: caché larga. Sin ella, 1 hora.
                versioned = url.path.lstrip("/") in ASSETS and url.query == ASSETS[url.path.lstrip("/")].split("?", 1)[1]
                cache = "max-age=31536000, immutable" if versioned else "max-age=3600"
                return self.send(200, data, ctype, headers={"Cache-Control": cache})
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
                if url.path.startswith("/api/"):  # fetch() no debe seguir la redirección a una página HTML
                    return self.json(401, {"error": "La sesión ha caducado.", "redirect": "/login"})
                return self.redirect("/login")
            q = parse_qs(url.query)
            csrf = sess.csrf(nonce)
            if url.path == "/":
                return self.loading("Estadísticas", csrf, "/api/estadisticas?" + url.query)
            if url.path == "/api/estadisticas":
                return self.api(lambda: self.stats_page(s, vault, q))
            if url.path == "/label":
                return self.label_page(s, q, csrf, url.query)
            if url.path == "/api/asuntos":
                return self.api(lambda: self.subjects_api(s, vault, q, csrf))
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
            if path == "/review":
                if not nonce:
                    return self.redirect("/login")
                if not sess.check_csrf(nonce, f.get("csrf")):
                    return self.send(403, "CSRF", "text/plain; charset=utf-8")
                return self.review_post(s, vault, f)
            if path == "/accounts/order":
                # Solo el orden en que el panel enseña las cuentas: no toca credenciales, así que basta el CSRF.
                if not nonce:
                    return self.redirect("/login")
                if not sess.check_csrf(nonce, f.get("csrf")):
                    return self.send(403, "CSRF", "text/plain; charset=utf-8")
                move_account(s, f.get("account", ""), -1 if f.get("dir") == "up" else 1)
                return self.redirect("/accounts")
            if path == "/move":
                if not nonce:
                    return self.redirect("/login")
                if not sess.check_csrf(nonce, f.get("csrf")):
                    return self.send(403, "CSRF", "text/plain; charset=utf-8")
                return self.move_post(s, vault, f, self.form_all.get("m", []))
            self.send(404, "No encontrado", "text/plain; charset=utf-8")

        def move_post(self, s: Settings, vault, f: dict, picked: list[str]):
            """Cambia de etiqueta los correos marcados en la lista de una etiqueta y vuelve a ella."""
            period = f.get("period", DEFAULT_PERIOD)
            period = period if period in stats.PERIOD_KEYS else DEFAULT_PERIOD
            from_label, label = f.get("from", ""), f.get("label", "")
            back = {"account": f.get("account", ""), "label": from_label, "period": period, **_order_back(f)}
            try:
                acc = s.account(f.get("account", ""))
            except Exception:
                return self.redirect("/")
            items = [tuple(v.split(":", 1)) for v in picked if ":" in v]
            db = dbm.connect(s.db_path)
            try:
                msgs = move(s, acc, app.opener_factory(vault), db, items, from_label, label)
                back["movidos"], back["a"] = len(msgs), label
                if f.get("regla") == "1":
                    back["reglas"] = sum(add_sender_rule(s, acc.id, m.sender, label)
                                         for m in {m.sender: m for m in msgs if m.sender}.values())
                    if f.get("pasados") == "1":
                        back["pasados"] = app.queue_backfill(vault, acc, (m.sender for m in msgs), label, from_label)
                app.live.forget(acc.id)
            except ReviewError as ex:
                back["aviso"] = str(ex)
            except Exception as ex:
                log.error("Mover correos en %s: %s", acc.id, ex)
                back["aviso"] = "No se pudo cambiar la etiqueta en Gmail. Inténtalo de nuevo."
            finally:
                db.close()
            return self.redirect("/label?" + urlencode(back))

        def review_post(self, s: Settings, vault, f: dict):
            """Clasifica a mano un correo de «Por revisar» y vuelve a la lista con el resultado."""
            period = f.get("period", DEFAULT_PERIOD)
            period = period if period in stats.PERIOD_KEYS else DEFAULT_PERIOD
            label = f.get("label", "")
            back = {"account": f.get("account", ""), "label": s.fallback_label, "period": period, **_order_back(f)}
            try:
                acc = s.account(f.get("account", ""))
            except Exception:
                return self.redirect("/")
            db = dbm.connect(s.db_path)
            try:
                m = reclassify(s, acc, app.opener_factory(vault), db, f.get("uid", ""), f.get("msgid", ""), label)
                back["hecho"] = label
                if f.get("regla") == "1":
                    back["regla"] = "nueva" if add_sender_rule(s, acc.id, m.sender, label) else "ya"
                    if f.get("pasados") == "1":
                        back["pasados"] = app.queue_backfill(vault, acc, [m.sender], label, s.fallback_label)
                app.live.forget(acc.id)  # las cifras de esa cuenta han cambiado
            except ReviewError as ex:
                back["aviso"] = str(ex)
            except Exception as ex:
                log.error("Clasificar a mano en %s: %s", acc.id, ex)
                back["aviso"] = "No se pudo clasificar en Gmail. Inténtalo de nuevo."
            finally:
                db.close()
            return self.redirect("/label?" + urlencode(back))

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
            return self.send(200, self.accounts_page(order_accounts(app.load_settings()), vault, csrf, msg=msg, err=err,
                                                     where=action))

        # ----- páginas -----
        def login_page(self, vault, error=""):
            if not vault.get("web.password_hash"):
                return page("Configurar", "<div class='card'><p>El panel no tiene contraseña. "
                            "Ejecuta <code>roost panel-password</code> en el servidor.</p></div>")
            err = f"<p class='error'>{e(error)}</p>" if error else ""
            return page("Entrar", "<div class='card login'><img class='big-logo' src='/icon-192.png' alt=''>"
                        f"<h1>Entrar</h1><p class='note'>Panel de tu clasificador de correo</p>{err}"
                        "<form method='post' action='/login' data-cargando='Entrando…'>"
                        "<input type='password' name='password' autocomplete='current-password' autofocus required>"
                        "<button>Entrar</button></form></div>")

        def stats_page(self, s: Settings, vault, q):
            period = q.get("period", [DEFAULT_PERIOD])[0]
            period = period if period in stats.PERIOD_KEYS else DEFAULT_PERIOD
            accounts = [a.id for a in s.accounts]
            account = q.get("account", [""])[0]
            account = account if account in accounts else ""
            shown = [a for a in s.accounts if not account or a.id == account]
            order = q.get("orden", [""])[0]
            order = order if order in dict(ORDERS) else ORDERS[0][0]
            opener = app.opener_factory(vault)
            counts = app.live.get(shown, period, stats.period_start(period, s.tz), opener, deadline=app.deadline,
                                  latest=order == "recientes")  # fechas solo con «Más reciente»: son más consultas
            if app.prefetch:  # el resto de periodos de todas las cuentas, para que cambiar de filtro sea inmediato
                app.live.prefetch(s.accounts, {k: stats.period_start(k, s.tz) for k, _ in stats.PERIODS}, opener)
            db = dbm.connect(s.db_path)
            try:
                d = stats.query(db, period, s.tz, account)
            finally:
                db.close()

            def link(**kw):
                p = {"period": period, "account": account, "orden": order, **kw}
                if p["orden"] == ORDERS[0][0]:
                    p["orden"] = ""  # el orden por defecto no ensucia la URL
                return "/?" + urlencode({k: v for k, v in p.items() if v})

            def when(dt):
                return dt.astimezone(s.tz).strftime("%d/%m/%Y %H:%M:%S")

            pills = "<span class='lbl'>Periodo</span>" + "".join(f"<a class='{'on' if k == period else ''}' href='{e(link(period=k))}'>{e(n)}</a>"
                            for k, n in stats.PERIODS)
            accp = f"<span class='lbl'>Cuenta</span><a class='{'' if account else 'on'}' href='{e(link(account=''))}'>Todas</a>" + "".join(
                f"<a class='{'on' if a == account else ''}' href='{e(link(account=a))}'>{e(a)}</a>"
                for a in accounts)
            orderp = "<span class='lbl'>Orden</span>" + "".join(
                f"<a class='{'on' if k == order else ''}' href='{e(link(orden=k))}'>{e(n)}</a>" for k, n in ORDERS)
            ok = [c for c in counts if c.total is not None and not c.error]
            total = sum(c.total for c in ok) if ok else "—"
            tiles = f"<div class='tile total' title='Cada correo cuenta una vez aunque tenga varias etiquetas'><span>Total con etiqueta</span><b>{total}</b></div>" + "".join(
                f"<a class='tile' href='{e(link(account=c.account))}' title='Ver solo {e(c.account)}'>"
                f"<span>{e(c.account)}</span><b>{'—' if c.total is None else c.total}</b></a>"
                for c in counts)
            fetched = (f"<p class='note fetched'>Leído de Gmail el {e(when(min(c.fetched_at for c in counts)))} "
                       f"({e(s.timezone)}).<br>Se guarda en caché {live.CACHE_SECONDS // 60} minutos.</p>") if counts else ""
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
                if order == "carpetas":
                    inner = label_tree(c.account, c.by_label, period, s.fallback_label)
                elif order == "recientes":
                    inner = label_table(c.account, c.by_label, period, s.fallback_label, c.latest,
                                        lambda iso: datetime.fromisoformat(iso).astimezone(s.tz).strftime("%d/%m %H:%M"))
                else:
                    inner = label_table(c.account, c.by_label, period, s.fallback_label)
                blocks.append(f"<div class='card'>{head}{inner}</div>")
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
                    f"<div class='pills'>{accp}</div><div class='pills'>{orderp}</div></div>"
                    + filter_bar([
                        ("Periodo", [(link(period=k), n, k == period) for k, n in stats.PERIODS]),
                        ("Cuenta", [(link(account=""), "Todas", not account)]
                         + [(link(account=a), a, a == account) for a in accounts]),
                        ("Orden", [(link(orden=k), n, k == order) for k, n in ORDERS])])
                    + f"{retry}{fetched}<div class='tiles'>{tiles}</div>"
                    f"<div class='grid'>{''.join(blocks) or '<p>No hay cuentas configuradas.</p>'}</div>"
                    f"{roost_card}")
            datos = {
                "periodo": period, "cuenta": account or None, "orden": order, "total": total if ok else None,
                "cuentas": [{"cuenta": c.account, "total": c.total, "leido": c.fetched_at.isoformat(timespec="seconds"),
                             "etiquetas": [{"etiqueta": lab, "correos": n} for lab, n in c.by_label],
                             "error": c.error or None, "tiempo_agotado": c.timed_out} for c in counts],
                "roost": {"total": d["total"], "simulados": d["simulated"],
                          "por_etiqueta": [{"cuenta": a, "etiqueta": lab, "correos": n} for a, lab, n, _ in d["by_label"]],
                          "serie": [{"periodo": k, "por_cuenta": dict(c)} for k, c in d["series"]]},
            }
            return body, datos

        @staticmethod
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

        def label_page(self, s: Settings, q, csrf, query: str):
            acc, label, period = self.label_args(s, q)
            back = "<a class='back' href='/?" + e(urlencode({"period": period})) + "'>← Volver</a>"
            if acc is None:
                return self.send(200, page("Error", back + "<p>Cuenta o etiqueta no válidas.</p>", csrf, "/"))
            notice = ""
            if done := q.get("hecho", [""])[0]:
                rule = {"nueva": f" Regla creada: los próximos correos de ese remitente irán a «{done}».",
                        "ya": " Ya había una regla manual para ese remitente; no se ha cambiado."}.get(q.get("regla", [""])[0], "")
                notice = f"<p class='msg ok' role='status'>Correo clasificado en «{e(done)}».{e(rule)}</p>"
            if (moved := q.get("movidos", [""])[0]).isdigit() and (to := q.get("a", [""])[0]):
                n, rules = int(moved), q.get("reglas", [""])[0]
                text = f"{n} correo{'s' if n != 1 else ''} movido{'s' if n != 1 else ''} a «{to}»."
                if rules.isdigit():
                    text += (f" Reglas nuevas: {rules}; los próximos de esos remitentes irán a «{to}»." if int(rules)
                             else " Esos remitentes ya tenían regla manual; no se ha cambiado.")
                notice = f"<p class='msg ok' role='status'>{e(text)}</p>"
            if (past := q.get("pasados", [""])[0]).isdigit() and int(past):
                who = "ese remitente" if past == "1" else f"esos {past} remitentes"
                notice += (f"<p class='msg ok' role='status'>Aplicando la regla a los correos anteriores de {e(who)} "
                           f"en segundo plano. Puedes seguir usando el panel; el avance se ve en "
                           f"<a href='/rules'>Reglas</a>.</p>")
            if warn := q.get("aviso", [""])[0]:
                notice += f"<p class='msg error' role='alert'>{e(warn[:300])}</p>"
            self.loading(label, csrf, "/api/asuntos?" + query, before=back + notice)

        def subjects_api(self, s: Settings, vault, q, csrf: str):
            acc, label, period = self.label_args(s, q)
            if acc is None:
                return "<p>Cuenta o etiqueta no válidas.</p>", {"error": "Cuenta o etiqueta no válidas."}
            return self.subjects(s, vault, acc, label, period, csrf, mail_order(q.get("orden", [""])[0]))

        def subjects(self, s: Settings, vault, acc: Account, label: str, period: str, csrf: str = "",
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
                attrs = _gmail_attrs(acc.email, m)
                open_btn = (f"<a class='open-gmail' {attrs} target='_blank' rel='noopener noreferrer'>"
                            f"Abrir en Gmail<span class='sr'> (se abre fuera del panel)</span></a>") if attrs else ""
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
                attrs = _gmail_attrs(acc.email, m)
                return (f"<a class='open-gmail-link' {attrs} target='_blank' rel='noopener noreferrer' "
                        f"title='Abrir en Gmail'>{text}</a>") if attrs else text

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
                    + (self.review_list(msgs, choices, review_card) if review else
                       f"<div class='card'>{bulk}<div class='scroll'><table class='stack subjects'><tr>{head_pick}<th>Fecha</th>"
                       f"<th>Remitente</th><th>Asunto</th></tr>{rows}</table></div></div>")), datos

        @staticmethod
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

        def rules_page(self, s: Settings, csrf):
            parts = ["<h1>Reglas</h1><p class='note'>Solo lectura. Se editan en config/rules/ "
                     "y con <code>roost learn --apply</code>. Las manuales mandan sobre las aprendidas.</p>"]
            if s.security_label:
                parts.append(f"<p class='note'>Seguridad activada: los correos cuyo asunto hable de un problema de "
                             f"seguridad van a <span class='chip'>{e(s.security_label)}</span> antes que cualquier regla.</p>")
            if jobs := app.backfill.jobs():
                badge = {"pendiente": "learned", "en curso": "manual", "hecho": "yes", "error": "no"}

                def result(j):
                    if j.state == "error":
                        return f"<span class='error'>{e(j.error)}</span>"
                    if j.state == "hecho":
                        return f"{j.changed} correo{'s' if j.changed != 1 else ''}"
                    return "—"

                rows = "".join(
                    f"<tr><td class='state'><span class='badge {badge[j.state]}'>{e(j.state)}</span></td>"
                    f"<td>{e(j.account)}</td><td class='value'><code class='value'>{e(j.sender)}</code></td>"
                    f"<td class='label'><span class='chip'>{e(j.label)}</span></td><td>{result(j)}</td></tr>"
                    for j in jobs)
                parts.append("<div class='card jobs'><h2>Reglas aplicadas a correos anteriores</h2>"
                             "<p class='note'>En segundo plano, de una en una. Recarga para ver el avance; "
                             "la lista se pierde al reiniciar el panel.</p>"
                             f"<div class='scroll'><table class='stack rules'><tr><th>Estado</th><th>Cuenta</th>"
                             f"<th>Remitente</th><th>Etiqueta</th><th>Correos</th></tr>{rows}</table></div></div>")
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
                return (f"<div class='card'><h2>{e(title)}</h2><form class='form' method='post' action='/accounts' data-cargando='Probando la conexión con Gmail…'>"
                        f"<input type='hidden' name='csrf' value='{e(csrf)}'>"
                        f"<input type='hidden' name='action' value='{name}'>{fields}"
                        f"<button>{e(button)}</button></form>{notice(name)}</div>")

            def secrets(prefix):
                return (field(f"{prefix}-app", "Contraseña de aplicación (16 letras)",
                              f"<input id='{prefix}-app' type='password' name='app_password' autocomplete='off' required>")
                        + field(f"{prefix}-panel", "Contraseña del panel",
                                f"<input id='{prefix}-panel' type='password' name='panel_password' "
                                f"autocomplete='current-password' required>"))

            def arrows(i, a):
                """Subir/bajar la cuenta en el orden del panel (Estadísticas la enseña en este orden)."""
                def btn(d, sym, text, off):
                    return ("<button disabled aria-hidden='true' tabindex='-1'>" + sym + "</button>" if off else
                            f"<form method='post' action='/accounts/order' data-cargando='Guardando el orden…'>"
                            f"<input type='hidden' name='csrf' value='{e(csrf)}'>"
                            f"<input type='hidden' name='account' value='{e(a.id)}'>"
                            f"<input type='hidden' name='dir' value='{d}'>"
                            f"<button aria-label='{e(text)} {e(a.id)}' title='{e(text)}'>{sym}</button></form>")
                return (f"<td class='order'>{btn('up', '↑', 'Subir', i == 0)}"
                        f"{btn('down', '↓', 'Bajar', i == len(s.accounts) - 1)}</td>")

            rows = "".join(
                f"<tr>{arrows(i, a) if len(s.accounts) > 1 else ''}<td>{e(a.id)}</td><td>{e(a.email)}</td><td>"
                + ("<span class='badge yes'>sí</span>" if vault.get(Vault.app_password_key(a.id))
                   else "<span class='badge no'>NO</span>") + "</td></tr>"
                for i, a in enumerate(s.accounts))
            order_th = "<th>Orden</th>" if len(s.accounts) > 1 else ""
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
                + ("<p class='note'>Con ↑ y ↓ eliges en qué orden salen las cuentas en Estadísticas.</p>"
                   if len(s.accounts) > 1 else "")
                +
                "<div class='card'><div class='scroll'><table class='striped'>"
                f"<thead><tr>{order_th}<th>Id</th><th>Correo</th><th>Contraseña</th></tr></thead>"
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
