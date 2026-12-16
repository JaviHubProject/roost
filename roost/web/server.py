"""Panel web local: servidor, sesiones y rutas.

Servidor de la biblioteca estándar (sin dependencias). Pensado para LAN o
Tailscale, nunca para Internet: ver docs/seguridad.md.

Aquí están el App (estado del panel: cachés, colas en segundo plano), el control de acceso y las
rutas, con los cambios que piden los formularios. El HTML de cada sección vive en su módulo:
ui.py (piezas comunes), resumen.py, correos.py (lista de una etiqueta y «Por revisar»),
reglas.py, cuentas.py y herramientas.py.
"""

from __future__ import annotations

import json
import logging
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from urllib.parse import parse_qs, urlencode, urlparse

from roost import db as dbm
from roost import history, tools
from roost.accounts import AccountError, add_account, normalize_app_password, set_app_password
from roost.backfill import Backfill, BackfillQueue, valid_sender
from roost.classify import validate_label
from roost.config import Account, ConfigError, Settings
from roost.jobs import default_opener
from roost.learn import is_learnable_label
from roost.review import ReviewError, add_sender_rule, move, reclassify
from roost.vault import Vault, verify_password
from roost.web import correos, cuentas, herramientas, live, reglas, resumen, stats, ui
from roost.web.auth import Sessions, Throttle, ip_allowed
from roost.web.correos import _order_back, past_text, result_text, sort_mails  # noqa: F401 - sort_mails, para las pruebas
from roost.web.cuentas import move_account, order_accounts
from roost.web.resumen import DEFAULT_PERIOD, label_table, label_tree, worker_notice  # noqa: F401 - para las pruebas
from roost.web.tareas import TareaError, Tareas
from roost.web.ui import ASSETS, LOADER, MANIFEST, NOSCRIPT, STATIC, _fmt, e, gmail_link, page  # noqa: F401

log = logging.getLogger("roost.web")
COOKIE = "roost_session"
MAX_BODY = 16384  # holgado para mover hasta MAX_MOVE correos de una vez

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


# Páginas de análisis de Herramientas: ruta -> (título, ruta JSON).
TOOL_PAGES = {"/tools/senders": ("Remitentes", "/api/tools/senders"), "/tools/heavy": ("Pesados", "/api/tools/heavy"),
              "/tools/unsubscribe": ("Bajas", "/api/tools/unsubscribe"),
              "/tools/preview": ("Herramientas", "/api/tools/preview")}


class App:
    def __init__(self, settings_loader, opener_factory=None, prefetch=True):
        self.load_settings = settings_loader
        self.opener_factory = opener_factory or (lambda vault: default_opener(vault, timeout=live.IMAP_TIMEOUT))
        self.deadline = live.DEADLINE_SECONDS  # lo más que una página espera a Gmail
        self.throttle = Throttle()
        self.live = live.LiveStats()
        self.prefetch = prefetch  # precargar el resto de periodos al abrir Estadísticas
        # Reglas aplicadas a correos anteriores, en segundo plano; al terminar, las cifras cambian.
        self.backfill = BackfillQueue(on_done=self._backfill_done, db_path=self.db_path)
        # Clasificar y mover desde el panel con JavaScript: la página no espera a Gmail (ver tareas.py).
        self.tareas = Tareas(db_path=self.db_path)

    def db_path(self):
        return self.load_settings().db_path

    def _backfill_done(self, job: Backfill) -> None:
        """Al terminar una regla en correos anteriores: sus cifras han cambiado y va al historial."""
        self.live.forget(job.account)
        if job.error or not job.changes:
            return
        db = dbm.connect(self.db_path())
        try:
            history.record(db, job.account, "backfill", f"{job.sender} → «{job.label}»", job.changes,
                           added=job.label, removed=job.remove)
        finally:
            db.close()

    def resume(self) -> int:
        """Vuelve a encolar las reglas en correos anteriores que un reinicio dejó a medias."""
        s, vault, _ = self.context()
        n = 0
        for job in self.backfill.pending():
            try:
                acc = s.account(job.account)
            except ConfigError:
                continue
            self.backfill.add(job, lambda acc=acc: self.opener_factory(vault)(acc))
            n += 1
        return n

    def busy(self, account_id: str) -> str:
        """Qué se está cambiando en Gmail en esa cuenta ("" si nada). Mientras tanto sus cifras no
        valen: Estadísticas la enseña cargando hasta que termine."""
        if self.backfill.busy(account_id):
            return "Aplicando regla…"
        if self.tareas.busy(account_id):
            return "Clasificando…"
        return ""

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

        def loading(self, title: str, csrf: str, api: str, active: str = "/", before: str = "",
                    parts: bool = False) -> None:
            """Página que espera a Gmail: sale al momento con la cabecera, el menú y la animación.
            /app.js pide los datos a `api` (JSON) y los pone en <main>; si Gmail tarda más de
            `app.deadline`, el servidor responde con el aviso de Reintentar y, si ni eso llega a
            tiempo, app.js lo pone por su cuenta. `parts`: app.js pide los datos con partes=1 (cada
            cuenta llega por separado, ver stats_page)."""
            wait_s = f"{app.deadline + 5:g}"
            extra = " data-partes='1'" if parts else ""
            body = (f"{before}{LOADER}<main id='contenido' data-api='{e(api)}' data-timeout='{wait_s}'{extra}></main>"
                    f"{NOSCRIPT}")
            self.send(200, page(title, body, csrf, active))

        def api(self, render) -> None:
            """Respuesta JSON de /api/*: {"html": fragmento listo para <main>, "datos": lo mismo en
            datos}. Los errores de Gmail van dentro (con su aviso de Reintentar); un fallo
            inesperado responde 500 y app.js enseña el aviso."""
            try:
                html_, datos, *extra = render()
            except Exception:
                log.exception("Error al preparar %s", urlparse(self.path).path)
                return self.json(500, {"error": "Error inesperado. Revisa los registros del panel."})
            self.json(200, {"html": html_, "datos": datos, **(extra[0] if extra else {})})

        def wants_json(self) -> bool:
            """La petición viene de app.js (fetch) y espera JSON en vez de una redirección."""
            return "application/json" in self.headers.get("Accept", "")

        def queue(self, acc: Account, work, failed: str, what: str = ""):
            """Responde al momento (202) con el id de la tarea; `work()` se hace en segundo plano y
            devuelve el resultado (como en la redirección); app.js pregunta por él en /api/tarea."""
            def run() -> str:
                try:
                    r = work()
                except ReviewError as ex:
                    raise TareaError(str(ex)) from ex
                return " ".join(x for x in (result_text(r), past_text(r.get("pasados", ""))) if x)
            task = app.tareas.add(acc.id, run, failed, what=what)
            return self.json(202, {"tarea": task.id, "estado": task.state})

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
                return self.send(200, ui.login_page(vault))
            if not nonce:
                if url.path.startswith("/api/"):  # fetch() no debe seguir la redirección a una página HTML
                    return self.json(401, {"error": "La sesión ha caducado.", "redirect": "/login"})
                return self.redirect("/login")
            q = parse_qs(url.query)
            csrf = sess.csrf(nonce)
            if url.path == "/":
                return self.loading("Resumen", csrf, "/api/estadisticas?" + url.query, parts=True)
            if url.path == "/api/estadisticas":
                return self.api(lambda: resumen.stats_page(app, s, vault, q, parts=q.get("partes") == ["1"]))
            if url.path == "/api/cuenta":
                return self.api(lambda: resumen.account_api(app, s, vault, q))
            if url.path == "/label":
                return self.label_page(s, q, csrf, url.query)
            if url.path == "/api/asuntos":
                return self.api(lambda: correos.subjects_api(app, s, vault, q, csrf))
            if url.path == "/api/tarea":
                task = app.tareas.get(q.get("id", [""])[0])
                if task is None:
                    return self.json(404, {"estado": "error", "mensaje": "No se sabe cómo terminó (¿se ha reiniciado "
                                                                         "el panel?). Recarga la página."})
                return self.json(200, {"estado": task.state, "mensaje": task.message})
            if url.path == "/tools/history":
                first = {k: v[0] for k, v in q.items()}
                db = dbm.connect(s.db_path)
                try:
                    body = herramientas.history_page(s, db, app.tareas.recent(), csrf,
                                                     msg=first.get("ok", "")[:300], err=first.get("aviso", "")[:300])
                finally:
                    db.close()
                return self.send(200, page("Historial", body, csrf, active="/tools"))
            if url.path == "/tools":
                first = {k: v[0] for k, v in q.items()}
                body = herramientas.form_page(s, first, msg=first.get("ok", "")[:300], err=first.get("aviso", "")[:300])
                return self.send(200, page("Herramientas", body, csrf, active="/tools"))
            if url.path in TOOL_PAGES:
                title, api = TOOL_PAGES[url.path]
                return self.loading(title, csrf, api + "?" + url.query, active="/tools")
            if url.path.startswith("/api/tools/"):
                def fmt(d):
                    return _fmt(d, s)
                render = {
                    "/api/tools/preview": lambda: herramientas.preview_api(s, app, vault, q, csrf, fmt, gmail_link),
                    "/api/tools/senders": lambda: herramientas.senders_api(s, app, vault, q, fmt),
                    "/api/tools/heavy": lambda: herramientas.heavy_api(s, app, vault, q, fmt, gmail_link),
                    "/api/tools/unsubscribe": lambda: herramientas.unsubscribe_api(s, app, vault, q, fmt),
                }.get(url.path)
                if render:
                    return self.api(render)
            if url.path == "/rules":
                first = {k: v[0] for k, v in q.items()}
                return self.send(200, reglas.rules_page(app, s, csrf, first))
            if url.path == "/accounts":
                return self.send(200, cuentas.accounts_page(s, vault, csrf))
            self.send(404, page("No encontrado", "<div class='card'><h1>No encontrado</h1>"
                                "<p>Esta página no existe.</p><a class='button' href='/'>Ir al resumen</a></div>", csrf))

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
                    return self.send(429, ui.login_page(vault, "Demasiados intentos. Espera unos minutos."))
                if verify_password(f.get("password", ""), vault.get("web.password_hash")):
                    app.throttle.reset(ip)
                    ck = (f"{COOKIE}={sess.issue()}; HttpOnly; SameSite=Strict; Path=/; "
                          f"Max-Age={s.web_session_hours * 3600}")
                    return self.redirect("/", {"Set-Cookie": ck})
                app.throttle.fail(ip)
                log.warning("Inicio de sesión fallido desde %s", ip)
                return self.send(401, ui.login_page(vault, "Contraseña incorrecta."))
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
                    return self.json(401, {"error": "La sesión ha caducado.", "redirect": "/login"}) \
                        if self.wants_json() else self.redirect("/login")
                if not sess.check_csrf(nonce, f.get("csrf")):
                    return self.json(403, {"error": "La página ha caducado. Recárgala."}) \
                        if self.wants_json() else self.send(403, "CSRF", "text/plain; charset=utf-8")
                return self.review_post(s, vault, f)
            if path == "/accounts/order":
                # Solo el orden en que el panel enseña las cuentas: no toca credenciales, así que basta el CSRF.
                if not nonce:
                    return self.redirect("/login")
                if not sess.check_csrf(nonce, f.get("csrf")):
                    return self.send(403, "CSRF", "text/plain; charset=utf-8")
                move_account(s, f.get("account", ""), -1 if f.get("dir") == "up" else 1)
                return self.redirect("/accounts")
            if path == "/tools/run":
                if not nonce:
                    return self.json(401, {"error": "La sesión ha caducado.", "redirect": "/login"}) \
                        if self.wants_json() else self.redirect("/login")
                if not sess.check_csrf(nonce, f.get("csrf")):
                    return self.json(403, {"error": "La página ha caducado. Recárgala."}) \
                        if self.wants_json() else self.send(403, "CSRF", "text/plain; charset=utf-8")
                return self.tools_post(s, vault, f)
            if path == "/rules/suggest":
                if not nonce:
                    return self.redirect("/login")
                if not sess.check_csrf(nonce, f.get("csrf")):
                    return self.send(403, "CSRF", "text/plain; charset=utf-8")
                return self.suggest_post(s, vault, f)
            if path == "/history/undo":
                if not nonce:
                    return self.redirect("/login")
                if not sess.check_csrf(nonce, f.get("csrf")):
                    return self.send(403, "CSRF", "text/plain; charset=utf-8")
                return self.undo_post(s, vault, f)
            if path == "/move":
                if not nonce:
                    return self.json(401, {"error": "La sesión ha caducado.", "redirect": "/login"}) \
                        if self.wants_json() else self.redirect("/login")
                if not sess.check_csrf(nonce, f.get("csrf")):
                    return self.json(403, {"error": "La página ha caducado. Recárgala."}) \
                        if self.wants_json() else self.send(403, "CSRF", "text/plain; charset=utf-8")
                return self.move_post(s, vault, f, self.form_all.get("m", []))
            self.send(404, "No encontrado", "text/plain; charset=utf-8")

        def tools_post(self, s: Settings, vault, f: dict):
            """Acción en masa de Herramientas, confirmada tras la vista previa. Una tarea en segundo plano
            por cuenta (con los correos que vio la vista previa, n_<cuenta>). Desde app.js responde con
            las tareas; sin JavaScript, vuelve a Herramientas con el aviso de que está en marcha."""
            back = {k: v for k, v in f.items() if k in tools.Filtro.__dataclass_fields__ or k == "account"}  # sin secretos

            def fail(text: str):
                if self.wants_json():
                    return self.json(400, {"error": text})
                return self.redirect("/tools?" + urlencode({**back, "aviso": text}))

            accounts = herramientas.chosen_accounts(s, f.get("account", ""))
            if accounts is None:
                return fail("Cuenta no válida.")
            if f.get("confirmo") != "1":
                return fail("Marca la casilla de confirmación.")
            # Puede mandar a la Papelera miles de correos: se pide otra vez la contraseña del panel.
            ip = self.client_address[0]
            if app.throttle.blocked(ip):
                return fail("Demasiados intentos. Espera unos minutos.")
            if not verify_password(f.get("panel_password", ""), vault.get("web.password_hash")):
                app.throttle.fail(ip)
                log.warning("Contraseña del panel incorrecta en Herramientas desde %s", ip)
                return fail("Contraseña del panel incorrecta.")
            app.throttle.reset(ip)
            # «accion» y no «action»: un campo con ese nombre tapa form.action en el navegador.
            action, new_label = f.get("accion", ""), f.get("new_label", "").strip()
            try:
                flt = tools.Filtro.from_form(f)
                tools.check(flt, action, new_label)
            except tools.ToolError as ex:
                return fail(str(ex))
            seen = {a.id: int(f[f"n_{a.id}"]) for a in accounts if f.get(f"n_{a.id}", "").isdigit()}
            targets = [a for a in accounts if seen.get(a.id)]
            if not targets:
                return fail("En la vista previa no había correos. Repítela.")

            added, removed = tools.history_args(action, flt, new_label)
            detail = tools.history_detail(flt)
            what = history.summary_text(action, detail)

            def job(acc):
                def work() -> str:
                    changed: list = []
                    try:
                        with app.opener_factory(vault)(acc) as g:
                            n = tools.run(g, flt, action, new_label, seen[acc.id], log=changed)
                    except tools.ToolError as ex:
                        raise TareaError(str(ex)) from ex
                    finally:
                        app.live.forget(acc.id)  # sus cifras han cambiado
                        if changed:  # también si falló a medias: lo hecho se puede deshacer
                            db = dbm.connect(s.db_path)
                            try:
                                history.record(db, acc.id, action, detail, changed, added=added, removed=removed)
                            finally:
                                db.close()
                    log.info("Herramientas: %s en %s, %d correos", action, acc.id, n)  # sin el filtro (direcciones, asuntos)
                    return tools.done_text(action, n, new_label, flt.label)
                return work

            tasks = [{"cuenta": a.id, "tarea": app.tareas.add(a.id, job(a), "No se pudo completar en Gmail. "
                                                              "Inténtalo de nuevo.", what=what).id} for a in targets]
            if self.wants_json():
                return self.json(202, {"tareas": tasks})
            who = ", ".join(a.id for a in targets)
            return self.redirect("/tools?" + urlencode({**back, "ok": f"En marcha en segundo plano ({who}). "
                                                        "Repite la vista previa en un rato para ver cómo ha quedado."}))

        def suggest_post(self, s: Settings, vault, f: dict):
            """Crea la regla sugerida (y, si se pide, la aplica a los correos anteriores)."""
            period = f.get("period", DEFAULT_PERIOD)
            period = period if period in stats.PERIOD_KEYS else DEFAULT_PERIOD
            to_review = f.get("volver") == "review" and s.fallback_label

            def back(**kw):
                if to_review:
                    return self.redirect("/label?" + urlencode({"account": f.get("account", ""), "label": s.fallback_label,
                                                                "period": period, **kw}))
                return self.redirect("/rules?" + urlencode(kw))

            sender, label = f.get("sender", "").strip().lower(), f.get("label", "")
            try:
                acc = s.account(f.get("account", ""))
                validate_label(label)
            except (ConfigError, ValueError):
                return back(aviso="Regla no válida.")
            if not valid_sender(sender) or not is_learnable_label(label, [s.fallback_label]):
                return back(aviso="Regla no válida.")
            try:
                created = add_sender_rule(s, acc.id, sender, label)
            except ReviewError as ex:
                return back(aviso=str(ex))
            if not created:
                return back(aviso=f"{sender} ya tenía una regla manual; no se ha cambiado.")
            log.info("Regla sugerida creada en %s", acc.id)
            kw = {"ok": f"Regla creada: los próximos correos de {sender} irán a «{label}»."}
            if f.get("pasados") == "1" and app.queue_backfill(vault, acc, [sender], label, s.fallback_label):
                kw["pasados"] = "1"
            return back(**kw)

        def undo_post(self, s: Settings, vault, f: dict):
            """Deshace un cambio del historial, en segundo plano, y vuelve al historial con el aviso."""
            def back(**kw):
                return self.redirect("/tools/history?" + urlencode(kw))

            aid = f.get("id", "")
            db = dbm.connect(s.db_path)
            try:
                act = history.get(db, int(aid)) if aid.isdigit() else None
                if act is None:
                    return back(aviso="Ese cambio no está en el historial.")
                try:
                    acc = s.account(act.account)
                except ConfigError:
                    return back(aviso=f"La cuenta {act.account} ya no está configurada.")
                if act.undone or not history.claim(db, act.id):
                    return back(aviso="Ese cambio ya se ha deshecho o se está deshaciendo.")
                if not act.undoable():
                    history.release(db, act.id)
                    return back(aviso="Ese cambio ya no se puede deshacer.")
                its = history.items(db, act.id)
            finally:
                db.close()

            def work() -> str:
                try:
                    with app.opener_factory(vault)(acc) as g:
                        n = history.undo(g, act, its)
                except history.UndoError as ex:
                    self._release(s, act.id)
                    raise TareaError(str(ex)) from ex
                except Exception:
                    self._release(s, act.id)
                    raise
                finally:
                    app.live.forget(acc.id)
                log.info("Deshecho el cambio %d en %s: %d correos", act.id, acc.id, n)
                missing = len(its) - n
                return (f"Deshecho en {n} correo{'s' if n != 1 else ''}."
                        + (f" {missing} ya no estaba{'n' if missing != 1 else ''} en Gmail." if missing > 0 else ""))

            app.tareas.add(acc.id, work, "No se pudo deshacer en Gmail. Inténtalo de nuevo.",
                           what=f"Deshacer: {history.summary_text(act.kind, act.summary)}")
            return back(ok=f"Deshaciendo en segundo plano ({act.account}). Recarga en un rato para ver cómo ha ido.")

        @staticmethod
        def _release(s: Settings, action_id: int) -> None:
            db = dbm.connect(s.db_path)
            try:
                history.release(db, action_id)
            finally:
                db.close()

        def move_post(self, s: Settings, vault, f: dict, picked: list[str]):
            """Cambia de etiqueta los correos marcados en la lista de una etiqueta y vuelve a ella.
            Desde app.js (JSON) no espera: lo hace en segundo plano y responde con la tarea."""
            period = f.get("period", DEFAULT_PERIOD)
            period = period if period in stats.PERIOD_KEYS else DEFAULT_PERIOD
            from_label, label = f.get("from", ""), f.get("label", "")
            back = {"account": f.get("account", ""), "label": from_label, "period": period, **_order_back(f)}
            try:
                acc = s.account(f.get("account", ""))
            except Exception:
                return self.json(400, {"error": "Cuenta no válida."}) if self.wants_json() else self.redirect("/")
            items = [tuple(v.split(":", 1)) for v in picked if ":" in v]

            def work() -> dict:
                db = dbm.connect(s.db_path)
                try:
                    msgs = move(s, acc, app.opener_factory(vault), db, items, from_label, label)
                    history.record(db, acc.id, "move", f"«{from_label}» → «{label}»",
                                   [(m.msgid, []) for m in msgs], added=label, removed=from_label)
                    r = {"movidos": len(msgs), "a": label}
                    if f.get("regla") == "1":
                        r["reglas"] = sum(add_sender_rule(s, acc.id, m.sender, label)
                                          for m in {m.sender: m for m in msgs if m.sender}.values())
                        if f.get("pasados") == "1":
                            r["pasados"] = app.queue_backfill(vault, acc, (m.sender for m in msgs), label, from_label)
                    app.live.forget(acc.id)
                    return r
                finally:
                    db.close()

            failed = "No se pudo cambiar la etiqueta en Gmail. Inténtalo de nuevo."
            if self.wants_json():
                return self.queue(acc, work, failed, f"Cambio de etiqueta: «{from_label}» → «{label}»")
            try:
                back.update(work())
            except ReviewError as ex:
                back["aviso"] = str(ex)
            except Exception as ex:
                log.error("Mover correos en %s: %s", acc.id, ex)
                back["aviso"] = failed
            return self.redirect("/label?" + urlencode(back))

        def review_post(self, s: Settings, vault, f: dict):
            """Clasifica a mano un correo de «Por revisar» y vuelve a la lista con el resultado.
            Desde app.js (JSON) no espera: lo hace en segundo plano y responde con la tarea."""
            period = f.get("period", DEFAULT_PERIOD)
            period = period if period in stats.PERIOD_KEYS else DEFAULT_PERIOD
            label = f.get("label", "")
            back = {"account": f.get("account", ""), "label": s.fallback_label, "period": period, **_order_back(f)}
            try:
                acc = s.account(f.get("account", ""))
            except Exception:
                return self.json(400, {"error": "Cuenta no válida."}) if self.wants_json() else self.redirect("/")

            def work() -> dict:
                db = dbm.connect(s.db_path)
                try:
                    m = reclassify(s, acc, app.opener_factory(vault), db, f.get("uid", ""), f.get("msgid", ""), label)
                    history.record(db, acc.id, "review", f"{m.sender} → «{label}»", [(m.msgid, [])],
                                   added=label, removed=s.fallback_label)
                    r = {"hecho": label}
                    if f.get("regla") == "1":
                        r["regla"] = "nueva" if add_sender_rule(s, acc.id, m.sender, label) else "ya"
                        if f.get("pasados") == "1":
                            r["pasados"] = app.queue_backfill(vault, acc, [m.sender], label, s.fallback_label)
                    app.live.forget(acc.id)  # las cifras de esa cuenta han cambiado
                    return r
                finally:
                    db.close()

            failed = "No se pudo clasificar en Gmail. Inténtalo de nuevo."
            if self.wants_json():
                return self.queue(acc, work, failed, f"Clasificado a mano en «{label}»")
            try:
                back.update(work())
            except ReviewError as ex:
                back["aviso"] = str(ex)
            except Exception as ex:
                log.error("Clasificar a mano en %s: %s", acc.id, ex)
                back["aviso"] = failed
            return self.redirect("/label?" + urlencode(back))

        def accounts_post(self, s: Settings, vault, f: dict, csrf: str):
            """Alta de cuenta o cambio de contraseña. Exige de nuevo la contraseña del panel."""
            ip = self.client_address[0]
            action = f.get("action")
            if app.throttle.blocked(ip):
                return self.send(429, cuentas.accounts_page(s, vault, csrf, err="Demasiados intentos. Espera unos minutos.",
                                                         where=action))
            if not verify_password(f.get("panel_password", ""), vault.get("web.password_hash")):
                app.throttle.fail(ip)
                log.warning("Contraseña del panel incorrecta al gestionar cuentas desde %s", ip)
                return self.send(401, cuentas.accounts_page(s, vault, csrf, err="Contraseña del panel incorrecta.",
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
                return self.send(400, cuentas.accounts_page(s, vault, csrf, err=str(ex), where=action))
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
            return self.send(200, cuentas.accounts_page(order_accounts(app.load_settings()), vault, csrf, msg=msg, err=err,
                                                     where=action))


        def label_page(self, s: Settings, q, csrf, query: str):
            acc, label, period = correos.label_args(s, q)
            back = "<a class='back' href='/?" + e(urlencode({"period": period})) + "'>← Volver</a>"
            if acc is None:
                return self.send(200, page("Error", back + "<p>Cuenta o etiqueta no válidas.</p>", csrf, "/"))
            self.loading(label, csrf, "/api/asuntos?" + query, before=back + correos.label_notice(q))


    return Handler


def serve(s: Settings, host: str = "0.0.0.0") -> int:
    from roost.config import load_settings
    app = App(lambda: load_settings(s.base_dir))
    if n := app.resume():
        log.info("Retomadas %d reglas en correos anteriores que un reinicio dejó a medias", n)
    httpd = ThreadingHTTPServer((host, s.web_port), make_handler(app))
    httpd.daemon_threads = True
    log.info("Panel en http://%s:%d (redes permitidas: %s)", host, s.web_port, ", ".join(s.web_allowed_networks))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0
