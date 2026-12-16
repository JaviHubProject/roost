"""Piezas comunes de las páginas del panel: cabecera, menú, avisos, filtros y fechas."""

from __future__ import annotations

import hashlib
import html
import json
from datetime import datetime
from importlib import resources
from urllib.parse import quote

from roost.config import Settings
from roost.jobs import to_utc_iso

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


NAV = (("/", "Resumen"), ("/rules", "Reglas"), ("/tools", "Herramientas"), ("/accounts", "Cuentas"))


def page_open(title: str, csrf: str | None = None, active: str = "") -> str:
    """Todo lo que va antes del contenido: cabecera HTML y barra de navegación.
    `active`: ruta de la sección actual, que se resalta en la barra."""
    nav = ""
    if csrf:
        links = "".join(f"<a href='{href}'{' aria-current=page' if href == active else ''}>{text}</a>"
                        for href, text in NAV)
        # «Salir» fuera de <nav>: en el móvil va arriba a la derecha, a la altura del logo, y el menú debajo.
        nav = (f"<nav>{links}</nav>"
               f"<form class='logout' method='post' action='/logout' data-cargando='Saliendo…'>"
               f"<input type='hidden' name='csrf' value='{e(csrf)}'><button>Salir</button></form>")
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


def _when(dt: datetime, s: Settings) -> str:
    return dt.astimezone(s.tz).strftime("%d/%m/%Y %H:%M:%S")


def ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 90:
        return "hace un momento"
    if seconds < 5400:
        return f"hace {round(seconds / 60)} min"
    if seconds < 172800:
        return f"hace {round(seconds / 3600)} h"
    return f"hace {round(seconds / 86400)} días"


def gmail_link(email: str, msgid: str) -> str:
    """Enlace para abrir un correo en Gmail: ?authuser=<cuenta> elige la cuenta y #all/<X-GM-MSGID en
    hexadecimal> abre ese correo. No se usa /mail/u/<cuenta>/: si esa cuenta no tiene la sesión
    abierta en el navegador, Gmail da «Temporary Error (404)» en vez de pedir entrar; con authuser
    enseña el selector de cuentas. nomobile=1 pide la versión de ordenador también en el móvil: la
    versión móvil de Gmail web pierde el #all/<id> al redirigir y acaba en la bandeja; la de
    ordenador abre el correo. '' si falta el id."""
    if not msgid.isdigit():
        return ""
    return f"https://mail.google.com/mail/?authuser={quote(email, safe='@')}&nomobile=1#all/{int(msgid):x}"


def _fmt(date_header: str, s: Settings) -> str:
    try:
        return datetime.fromisoformat(to_utc_iso(date_header)).astimezone(s.tz).strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return ""


# ----- páginas -----
def login_page(vault, error=""):
    if not vault.get("web.password_hash"):
        return page("Configurar", "<div class='card'><p>El panel no tiene contraseña. "
                    "Ejecuta <code>roost panel-password</code> en el servidor.</p></div>")
    err = f"<p class='error'>{e(error)}</p>" if error else ""
    return page("Entrar", "<div class='card login'><img class='big-logo' src='/icon-192.png' alt=''>"
                f"<h1>Entrar</h1><p class='note'>Panel de tu clasificador de correo</p>{err}"
                "<form method='post' action='/login' data-cargando='Entrando…'>"
                "<input type='password' name='password' autocomplete='current-password' autofocus required>"
                "<button>Entrar</button></form></div>")
