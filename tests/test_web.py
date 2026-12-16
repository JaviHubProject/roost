import html
import http.client
import json
import re
import threading
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import pytest

from roost import db as dbm
from roost.config import parse_settings
from roost.vault import Vault, hash_password
from roost.web import live, stats
from roost.web.auth import Sessions, Throttle, ip_allowed
from roost.web.server import App, make_handler
from tests.fakegmail import FakeGmail, msg

PASSWORD = "una-contraseña-larga"


class Client:
    def __init__(self, port):
        self.port, self.cookie = port, None

    def req(self, method, path, form=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = dict(headers or {})
        body = None
        if form is not None:
            body = urlencode(form)
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if self.cookie:
            headers["Cookie"] = self.cookie
        c.request(method, path, body=body, headers=headers)
        r = c.getresponse()
        data = r.read().decode()
        sc = r.getheader("Set-Cookie")
        if sc:
            self.cookie = sc.split(";")[0] if "Max-Age=0" not in sc else None
        c.close()
        return r, data

    def view(self, path):
        """Como el navegador con app.js: pide la página y, si espera datos (data-api), los pide a la
        ruta JSON y pone su "html" en <main>. Devuelve la respuesta de la ruta JSON y la página."""
        import json
        r, page = self.req("GET", path)
        m = re.search(r"<main id='contenido' data-api='([^']*)'[^>]*>", page)
        if not m:
            return r, page
        r, data = self.req("GET", html.unescape(m.group(1)))
        assert r.getheader("Content-Type") == "application/json; charset=utf-8"
        j = json.loads(data)
        self.last_json = j
        return r, page[:m.end()] + j.get("html", "") + page[m.end():]

    def login(self, pw=PASSWORD):
        return self.req("POST", "/login", {"password": pw})


@pytest.fixture
def env(tmp_path):
    raw = {"account": [{"id": "uno", "email": "uno@example.test"}]}
    state = {"networks": None}

    def loader():
        r = dict(raw)
        if state["networks"]:
            r["web"] = {"allowed_networks": state["networks"]}
        if state.get("fallback"):
            r["general"] = {"fallback_label": state["fallback"]}
        if state.get("more_accounts"):
            r["account"] = raw["account"] + [{"id": a, "email": f"{a}@example.test"} for a in state["more_accounts"]]
        return parse_settings(r, tmp_path)

    s = loader()
    s.config_dir.mkdir(parents=True)
    v = Vault(s.config_dir)
    v.create_key()
    v.set("web.password_hash", hash_password(PASSWORD))
    db = dbm.connect(s.db_path)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    dbm.record(db, "uno", "1", now, "a@x.test", "Compras", "manual", 1)
    dbm.record(db, "uno", "2", now, "b@x.test", "<script>alert(1)</script>", "manual", 0)
    db.commit()
    db.close()

    gmail = FakeGmail([msg(1, "a@x.test", labels=("Compras",))])
    gmail.messages["1"].subject = "<img src=x onerror=alert(1)>"
    gmail.messages["1"].date = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    state["opens"] = 0
    state["fail"] = False

    def opener(acc):
        state["opens"] += 1
        if state.get("gate"):
            state["gate"].wait(5)
        if state["fail"]:
            raise OSError("sin red")
        return gmail

    app = App(loader, opener_factory=lambda vault: opener, prefetch=False)  # la precarga, en su propia prueba
    state["app"] = app
    state["gmail"] = gmail
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield Client(httpd.server_address[1]), state, v
    httpd.shutdown()
    httpd.server_close()


def test_requires_login(env):
    c, *_ = env
    for path in ("/", "/rules", "/label?account=uno&label=Compras"):
        r, _ = c.req("GET", path)
        assert r.status == 303 and r.getheader("Location") == "/login"


def _get_raw(c, path):
    conn = http.client.HTTPConnection("127.0.0.1", c.port, timeout=10)
    conn.request("GET", path)
    r = conn.getresponse()
    data = r.read()
    conn.close()
    return r, data


@pytest.mark.parametrize("path,ctype,magic", [
    ("/logo.png", "image/png", b"\x89PNG\r\n\x1a\n"),
    ("/loader.png", "image/png", b"\x89PNG\r\n\x1a\n"),
    ("/favicon.ico", "image/x-icon", b"\x00\x00\x01\x00"),
    ("/favicon-32.png", "image/png", b"\x89PNG\r\n\x1a\n"),
    ("/apple-touch-icon.png", "image/png", b"\x89PNG\r\n\x1a\n"),
    ("/icon-192.png", "image/png", b"\x89PNG\r\n\x1a\n"),
    ("/icon-512.png", "image/png", b"\x89PNG\r\n\x1a\n"),
    ("/icon-maskable-512.png", "image/png", b"\x89PNG\r\n\x1a\n"),
])
def test_icons_public(env, path, ctype, magic):
    c, *_ = env
    r, data = _get_raw(c, path)  # sin iniciar sesión: la página de acceso también los usa
    assert r.status == 200 and r.getheader("Content-Type") == ctype and data.startswith(magic)


def test_manifest_and_head_links(env):
    import json
    c, *_ = env
    r, data = _get_raw(c, "/manifest.webmanifest")
    assert r.status == 200 and r.getheader("Content-Type") == "application/manifest+json"
    m = json.loads(data)
    assert m["name"] == "Roost" and {i["purpose"] for i in m["icons"]} == {"any", "maskable"}
    for icon in m["icons"]:
        assert _get_raw(c, icon["src"])[0].status == 200
    r, body = c.req("GET", "/login")
    for link in ("rel='icon' href='/favicon.ico'", "rel='apple-touch-icon' href='/apple-touch-icon.png'",
                 "rel='manifest' href='/manifest.webmanifest'", "<img class='logo' src='/logo.png'"):
        assert link in body
    assert "manifest-src 'self'" in r.getheader("Content-Security-Policy")


def test_wrong_password(env):
    c, *_ = env
    r, body = c.login("mala")
    assert r.status == 401 and c.cookie is None and "incorrecta" in body


def test_login_and_stats_escaped(env):
    c, *_ = env
    r, _ = c.login()
    assert r.status == 303 and c.cookie
    r, body = c.view("/?period=7d")
    assert r.status == 200
    assert "Compras" in body and "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;" in body
    assert "modo simulación" in body
    assert "default-src 'none'" in r.getheader("Content-Security-Policy")
    assert r.getheader("Cache-Control") == "no-store"


def test_cookie_flags(env):
    c, *_ = env
    conn = http.client.HTTPConnection("127.0.0.1", c.port)
    conn.request("POST", "/login", urlencode({"password": PASSWORD}),
                 {"Content-Type": "application/x-www-form-urlencoded"})
    sc = conn.getresponse().getheader("Set-Cookie")
    assert "HttpOnly" in sc and "SameSite=Strict" in sc


def test_label_page_reads_subjects_live_and_escapes(env):
    c, *_ = env
    c.login()
    r, body = c.view("/label?" + urlencode({"account": "uno", "label": "Compras", "period": "7d"}))
    assert r.status == 200
    assert "&lt;img src=x onerror=alert(1)&gt;" in body and "<img src=x" not in body
    assert "mostrando 1 de 1" in body


def test_label_page_rejects_unknown_account_or_bad_label(env):
    c, *_ = env
    c.login()
    _, body = c.view("/label?account=nadie&label=Compras")
    assert "no válidas" in body
    _, body = c.view("/label?" + urlencode({"account": "uno", "label": "[Gmail]/Todos"}))
    assert "no válidas" in body


def test_logout_needs_csrf(env):
    c, *_ = env
    c.login()
    r, _ = c.req("POST", "/logout", {"csrf": "falso"})
    assert r.status == 403 and c.cookie
    _, body = c.req("GET", "/")
    token = body.split("name='csrf' value='")[1].split("'")[0]
    r, _ = c.req("POST", "/logout", {"csrf": token})
    assert r.status == 303 and c.cookie is None


def test_network_allowlist(env):
    c, state, _ = env
    state["networks"] = ["192.168.0.0/16"]  # 127.0.0.1 queda fuera
    r, _ = c.req("GET", "/login")
    assert r.status == 403
    r, _ = c.login()
    assert r.status == 403


def test_changing_password_invalidates_sessions(env):
    c, _, vault = env
    c.login()
    assert c.req("GET", "/")[0].status == 200
    vault.delete("web.session_secret")
    assert c.req("GET", "/")[0].status == 303


def test_throttle_blocks_after_failures(env):
    c, *_ = env
    for _ in range(5):
        c.login("mala")
    r, _ = c.login()  # incluso con la buena
    assert r.status == 429


def test_tampered_cookie_rejected(env):
    c, *_ = env
    c.login()
    c.cookie = c.cookie[:-2] + ("00" if not c.cookie.endswith("00") else "11")
    assert c.req("GET", "/")[0].status == 303


# ---------- unidades ----------

@pytest.mark.parametrize("ip,ok", [
    ("127.0.0.1", True), ("192.168.1.10", True), ("100.101.102.103", True),
    ("::ffff:192.168.1.5", True), ("8.8.8.8", False), ("100.128.0.1", False), ("basura", False),
])
def test_ip_allowed(ip, ok):
    from roost.config import DEFAULT_NETWORKS
    assert ip_allowed(ip, DEFAULT_NETWORKS) is ok


def test_session_expiry():
    s = Sessions(b"k" * 32, hours=1)
    ck = s.issue(now=1000)
    assert s.verify(ck, now=1000 + 3599)
    assert s.verify(ck, now=1000 + 3601) is None
    assert Sessions(b"otra" * 8, 1).verify(ck, now=1000) is None


def test_throttle_unlocks():
    t = Throttle(limit=2, lock_seconds=60)
    t.fail("x", now=0)
    t.fail("x", now=1)
    assert t.blocked("x", now=2) and not t.blocked("x", now=62)


def test_stats_period_and_buckets(tmp_path):
    db = dbm.connect(tmp_path / "s.db")
    tz = ZoneInfo("Europe/Madrid")
    now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    dbm.record(db, "a", "1", "2026-12-13T23:30:00+00:00", "x@y.test", "L", "manual", 1)  # 14/12 en Madrid
    dbm.record(db, "a", "2", "2026-12-01T10:00:00+00:00", "x@y.test", "L", "manual", 1)
    dbm.record(db, "b", "3", "2026-11-20T10:00:00+00:00", "x@y.test", "M", "manual", 1)
    d = stats.query(db, "7d", tz, now=now)
    assert d["total"] == 1 and d["series"][0][0] == "2026-12-14"
    assert stats.query(db, "month", tz, now=now)["total"] == 2
    d = stats.query(db, "all", tz, now=now)
    assert d["total"] == 3 and [k for k, _ in d["series"]] == ["2026-12", "2026-11"]
    assert stats.query(db, "all", tz, account="b", now=now)["total"] == 1


# ----- alta de cuentas desde el panel -----

def _accounts_form(c):
    r, body = c.req("GET", "/accounts")
    assert r.status == 200
    return body.split("name='csrf' value='")[1].split("'")[0]


@pytest.fixture
def toml(tmp_path):
    p = tmp_path / "config" / "roost.toml"
    p.write_text('[[account]]\nid = "uno"\nemail = "uno@example.test"\n', encoding="utf-8")
    return p


def test_accounts_requires_login(env):
    c, *_ = env
    r, _ = c.req("GET", "/accounts")
    assert r.status == 303 and r.getheader("Location") == "/login"
    r, _ = c.req("POST", "/accounts", {"action": "add"})
    assert r.status == 303 and r.getheader("Location") == "/login"


def test_accounts_add(env, toml):
    c, _, v = env
    c.login()
    token = _accounts_form(c)
    r, body = c.req("POST", "/accounts", {
        "csrf": token, "action": "add", "account": "dos", "email": "dos@example.test",
        "app_password": "abcd efgh ijkl mnop", "panel_password": PASSWORD})
    assert r.status == 200 and "Cuenta dos añadida" in body and "Conexión con Gmail correcta" in body
    assert 'id = "dos"' in toml.read_text() and 'email = "dos@example.test"' in toml.read_text()
    assert v.app_password("dos") == "abcdefghijklmnop"
    assert "abcdefghijklmnop" not in body


def test_accounts_change_password(env, toml):
    c, _, v = env
    c.login()
    r, body = c.req("POST", "/accounts", {
        "csrf": _accounts_form(c), "action": "password", "account": "uno",
        "app_password": "qrstuvwxyzabcdef", "panel_password": PASSWORD})
    assert r.status == 200 and "Contraseña de uno cambiada" in body
    assert "<span class='badge yes'>sí</span>" in body
    assert v.app_password("uno") == "qrstuvwxyzabcdef"


def test_accounts_need_panel_password_and_csrf(env, toml):
    c, _, v = env
    c.login()
    before = toml.read_text()
    form = {"action": "add", "account": "dos", "email": "dos@example.test", "app_password": "abcdefghijklmnop"}
    r, body = c.req("POST", "/accounts", {**form, "csrf": _accounts_form(c), "panel_password": "mala"})
    assert r.status == 401 and "incorrecta" in body
    r, _ = c.req("POST", "/accounts", {**form, "csrf": "falso", "panel_password": PASSWORD})
    assert r.status == 403
    assert toml.read_text() == before and not v.get(v.app_password_key("dos"))


def test_accounts_rejects_bad_input(env, toml):
    c, _, v = env
    c.login()
    before = toml.read_text()
    for form in ({"account": "Mal Id", "email": "dos@example.test"},
                 {"account": "dos", "email": 'x"@y'},
                 {"account": "uno", "email": "otra@example.test"}):
        r, _ = c.req("POST", "/accounts", {**form, "action": "add", "app_password": "abcdefghijklmnop",
                                           "csrf": _accounts_form(c), "panel_password": PASSWORD})
        assert r.status == 400
    r, _ = c.req("POST", "/accounts", {"action": "add", "account": "dos", "email": "dos@example.test",
                                       "app_password": "  ", "csrf": _accounts_form(c),
                                       "panel_password": PASSWORD})
    assert r.status == 400
    assert toml.read_text() == before and not v.get(v.app_password_key("dos"))


# ----- estadísticas en vivo desde Gmail -----

def test_stats_live_from_gmail(env):
    c, *_ = env
    c.login()
    r, body = c.view("/?period=30d&orden=cantidad")
    assert r.status == 200
    assert "<p class='note fetched'>Leído de Gmail el" in body and ").<br>Se guarda en caché 5 minutos.</p>" in body
    assert "<a href='/label?account=uno&amp;label=Compras&amp;period=30d'>Compras</a></td><td class='num'>1</td>" in body
    assert "Clasificados por Roost" in body


def test_stats_cache_5_minutes(env, monkeypatch):
    c, state, _ = env
    now = [1000.0]
    monkeypatch.setattr(live, "_clock", lambda: now[0])
    c.login()
    c.view("/?period=30d")
    assert state["opens"] == 1
    c.view("/?period=30d")
    c.view("/?period=30d&account=uno")  # mismo periodo y cuenta: misma entrada de caché
    assert state["opens"] == 1
    c.view("/?period=7d")  # otro periodo: otra consulta
    assert state["opens"] == 2
    now[0] += live.CACHE_SECONDS + 1
    c.view("/?period=30d")
    assert state["opens"] == 3


def test_stats_gmail_error_not_cached(env):
    c, state, _ = env
    c.login()
    state["fail"] = True
    r, body = c.view("/?period=30d")
    assert r.status == 200 and "No se pudo leer de Gmail" in body
    state["fail"] = False
    _, body = c.view("/?period=30d")
    assert state["opens"] == 2 and "Compras" in body


def test_live_total_counts_each_message_once():
    m1 = msg(1, "a@x.test", labels=("Compras", "Facturas"))
    m2 = msg(2, "b@x.test", labels=("Compras",))
    g = FakeGmail([m1, m2, msg(3, "c@x.test")])
    total, rows = live.count_account(g, "all", None)
    assert rows == [("Compras", 2), ("Facturas", 1)]
    assert total == 2


def test_live_criteria():
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert live._criteria("24h", start) == ("X-GM-RAW", '"newer_than:1d"')
    assert live._criteria("24h", start, "has:userlabels") == ("X-GM-RAW", '"has:userlabels newer_than:1d"')
    assert live._criteria("30d", start) == ("SINCE", "01-Dec-2026")
    assert live._criteria("30d", start, "has:userlabels") == ("SINCE", "01-Dec-2026", "X-GM-RAW", '"has:userlabels"')
    assert live._criteria("all", None) == ("ALL",)
    assert live._criteria("all", None, "has:userlabels") == ("X-GM-RAW", '"has:userlabels"')


def test_accounts_message_below_its_form(env, toml):
    c, *_ = env
    c.login()
    _, body = c.req("POST", "/accounts", {
        "csrf": _accounts_form(c), "action": "password", "account": "uno",
        "app_password": "qrstuvwxyzabcdef", "panel_password": "mala"})
    add, change = body.index("<h2>Añadir cuenta</h2>"), body.index("<h2>Cambiar contraseña de aplicación</h2>")
    assert body.index("Contraseña del panel incorrecta") > change > add
    _, body = c.req("POST", "/accounts", {
        "csrf": _accounts_form(c), "action": "add", "account": "dos", "email": "dos@example.test",
        "app_password": "abcdefghijklmnop", "panel_password": PASSWORD})
    add, change = body.index("<h2>Añadir cuenta</h2>"), body.index("<h2>Cambiar contraseña de aplicación</h2>")
    assert add < body.index("Cuenta dos añadida") < change
    assert "<span class='badge no'>NO</span>" in body  # "uno" no tiene contraseña en el entorno de prueba


# ----- animación de carga -----

def test_page_responds_without_waiting_for_gmail(env):
    """Estadísticas y asuntos salen al momento con cabecera, menú y animación, sin tocar Gmail."""
    import time
    c, state, _ = env
    c.login()
    state["gate"] = gate = threading.Event()  # Gmail "colgado": quien lo abra se queda esperando
    for path, api in (("/?period=30d", "/api/estadisticas?period=30d"),
                      ("/label?" + urlencode({"account": "uno", "label": "Compras"}),
                       "/api/asuntos?account=uno&amp;label=Compras")):
        t0 = time.monotonic()
        r, body = c.req("GET", path)
        assert time.monotonic() - t0 < 1 and r.status == 200 and r.getheader("Content-Length")
        assert state["opens"] == 0  # la página no ha consultado Gmail
        assert "<nav>" in body and "class='loader'" in body and "Consultando Gmail…" in body
        assert f"data-api='{api}'" in body and re.search(r"<script src='/app\.js\?v=[0-9a-f]{12}'></script>", body)
        assert body.index("<nav>") < body.index("class='loader'") < body.index("id='contenido'")
        _balanced(body)
    gate.set()


def test_json_routes_return_the_same_data(env):
    c, *_ = env
    c.login()
    r, data = c.req("GET", "/api/estadisticas?period=30d&orden=cantidad")
    j = json.loads(data)
    assert r.status == 200 and r.getheader("Content-Type") == "application/json; charset=utf-8"
    assert "default-src 'none'" in r.getheader("Content-Security-Policy")
    d = j["datos"]
    assert d["periodo"] == "30d" and d["cuenta"] is None and d["total"] == 1
    [uno] = d["cuentas"]
    assert uno["cuenta"] == "uno" and uno["total"] == 1 and uno["error"] is None
    assert uno["etiquetas"] == [{"etiqueta": "Compras", "correos": 1}]
    assert d["roost"]["total"] == 2
    # el html es el mismo que antes salía en la página, con las mismas cifras
    assert "<a href='/label?account=uno&amp;label=Compras&amp;period=30d'>Compras</a></td><td class='num'>1</td>" in j["html"]
    assert f"<span class='count'>{d['roost']['total']}</span>" in j["html"]

    r, data = c.req("GET", "/api/asuntos?" + urlencode({"account": "uno", "label": "Compras", "period": "7d"}))
    j = json.loads(data)
    assert r.status == 200
    assert j["datos"]["total"] == 1 and j["datos"]["mostrados"] == 1
    assert j["datos"]["asuntos"][0]["asunto"] == "<img src=x onerror=alert(1)>"  # dato tal cual
    assert "&lt;img src=x onerror=alert(1)&gt;" in j["html"] and "<img src=x" not in j["html"]  # html escapado
    assert "mostrando 1 de 1" in j["html"]


def test_json_routes_without_session_answer_401_not_redirect(env):
    c, *_ = env
    for path in ("/api/estadisticas", "/api/asuntos?account=uno&label=Compras"):
        r, data = c.req("GET", path)
        assert r.status == 401 and json.loads(data)["redirect"] == "/login"


def test_json_route_bad_label_and_unexpected_error(env, monkeypatch):
    c, state, _ = env
    c.login()
    r, data = c.req("GET", "/api/asuntos?account=nadie&label=Compras")
    assert r.status == 200 and "no válidas" in json.loads(data)["html"]
    monkeypatch.setattr(stats, "query", lambda *a, **k: 1 / 0)
    r, data = c.req("GET", "/api/estadisticas")
    assert r.status == 500 and "Error inesperado" in json.loads(data)["error"]


def test_app_js_fetches_and_replaces_loader_or_shows_retry(env):
    c, state, _ = env
    r, js = c.req("GET", "/app.js")  # público, como la hoja de estilos
    assert r.status == 200 and r.getheader("Content-Type") == "text/javascript; charset=utf-8"
    for needed in ("fetch(api", "main.dataset.api", "loader.remove()", "AbortController", "Reintentar", "textContent"):
        assert needed in js
    c.login()
    _, body = c.req("GET", "/?period=7d")
    assert f"data-timeout='{state['app'].deadline + 5:g}'" in body


def test_csp_allows_only_own_script(env):
    c, *_ = env
    c.login()
    r, body = c.req("GET", "/?period=7d")
    csp = r.getheader("Content-Security-Policy")
    assert "script-src 'self'" in csp and "connect-src 'self'" in csp and "unsafe-inline" not in csp
    [tag] = re.findall(r"<script[^>]*>", body)  # nada en línea: solo el fichero propio
    assert re.fullmatch(r"<script src='/app\.js\?v=[0-9a-f]{12}'>", tag)


def test_loader_on_data_pages_not_on_others(env):
    c, *_ = env
    c.login()
    _, body = c.req("GET", "/label?" + urlencode({"account": "uno", "label": "Compras"}))
    assert "class='loader'" in body and "<noscript>" in body and body.count("<script") == 1
    for path in ("/rules", "/accounts"):
        _, body = c.req("GET", path)
        # Sin animación de entrada (no esperan a Gmail), pero con app.js para la de los formularios.
        assert "class='loader'" not in body and "<noscript>" not in body and body.count("<script") == 1


def test_every_post_form_shows_loading_animation(env):
    c, state, _ = env
    c.login()
    _, js = c.req("GET", "/app.js")
    for needed in ('addEventListener("submit"', "dataset.cargando", "dataset.enviando", "roost-anim", "pageshow"):
        assert needed in js, needed
    state["fallback"] = "Por revisar"
    state["gmail"].messages["7"] = msg(7, "n@x.test", labels=("Por revisar",),
                                       date=datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000"))
    pages = [c.req("GET", "/login")[1], c.req("GET", "/accounts")[1],
             c.view("/label?" + urlencode({"account": "uno", "label": "Por revisar", "period": "7d"}))[1],
             c.view("/label?" + urlencode({"account": "uno", "label": "Compras", "period": "7d"}))[1]]
    forms = [f for p in pages for f in re.findall(r"<form [^>]*method='post'[^>]*>", p)]
    assert len(forms) >= 6  # login, salir, 2 de cuentas, clasificar y mover
    for f in forms:
        assert "data-cargando='" in f, f


def test_loader_uses_roost_icon_without_svg(env):
    c, *_ = env
    c.login()
    _, body = c.req("GET", "/label?" + urlencode({"account": "uno", "label": "Compras"}))
    loader = body[body.index("class='loader'"):body.index("</div>", body.index("class='loader'"))]
    assert "src='/loader.png'" in loader and "width='80' height='80'" in loader
    assert "<svg" not in body
    from importlib import resources
    css = resources.files("roost.web").joinpath("style.css").read_text()
    assert "prefers-reduced-motion" in css


def test_head_on_loading_page(env):
    c, *_ = env
    c.login()
    r, body = c.req("HEAD", "/")
    assert r.status == 200 and body == ""


# ----- tiempo máximo de espera -----

def _wait_until(cond, seconds=3):
    import time
    end = time.monotonic() + seconds
    while not cond() and time.monotonic() < end:
        time.sleep(0.02)
    assert cond()


def test_stats_timeout_shows_retry_and_keeps_query_running(env):
    c, state, _ = env
    c.login()
    app = state["app"]
    app.deadline = 0.2
    state["gate"] = gate = threading.Event()
    r, body = c.view("/?period=30d")
    assert r.status == 200 and body.endswith("</html>")
    assert "Gmail no ha respondido a tiempo (uno)" in body
    assert "<a class='button' href='/?period=30d'>Reintentar</a>" in body
    _, body = c.view("/?period=30d")  # reintento con la consulta aún en curso: no abre otra
    assert "Reintentar" in body and state["opens"] == 1
    gate.set()
    _wait_until(lambda: not app.live._inflight)
    _, body = c.view("/?period=30d")  # terminó en segundo plano: sale de la caché
    assert state["opens"] == 1 and "Reintentar" not in body and ">Compras</a>" in body


def test_label_timeout_shows_retry(env):
    c, state, _ = env
    c.login()
    state["app"].deadline = 0.2
    state["gate"] = gate = threading.Event()
    _, body = c.view("/label?" + urlencode({"account": "uno", "label": "Compras", "period": "7d"}))
    gate.set()
    assert "Gmail no ha respondido en 0.2 segundos." in body
    assert "<a class='button' href='/label?account=uno&amp;label=Compras&amp;period=7d'>Reintentar</a>" in body


def test_gmail_error_offers_retry(env):
    c, state, _ = env
    c.login()
    state["fail"] = True
    _, body = c.view("/label?" + urlencode({"account": "uno", "label": "Compras"}))
    assert "No se pudo leer la etiqueta en Gmail." in body and "Reintentar" in body
    _, body = c.view("/?period=7d")
    assert "No se pudo leer de Gmail (uno)." in body and "Reintentar" in body


def test_live_stats_deadline():
    import time
    from roost.config import Account
    gate = threading.Event()

    class Slow(FakeGmail):
        def list_labels(self):
            gate.wait(5)
            return super().list_labels()

    ls = live.LiveStats()
    t = time.monotonic()
    [lc] = ls.get([Account("uno", "u@x.test")], "all", None, lambda a: Slow([]), deadline=0.1)
    assert time.monotonic() - t < 1 and lc.timed_out and lc.error and lc.total is None
    gate.set()


def test_web_opener_uses_short_imap_timeout(tmp_path):
    from roost.config import Account
    from roost.web.server import App as WebApp

    class V:
        def app_password(self, _):
            return "x" * 16

    g = WebApp(lambda: None).opener_factory(V())(Account("uno", "u@x.test"))
    assert g.timeout == live.IMAP_TIMEOUT < live.DEADLINE_SECONDS


# ----- diseño -----

def _balanced(body):
    """Comprueba que las etiquetas HTML abren y cierran en orden."""
    from html.parser import HTMLParser
    void = {"meta", "link", "img", "input", "br", "hr", "path", "rect"}

    class P(HTMLParser):
        stack = []

        def handle_starttag(self, tag, attrs):
            if tag not in void:
                self.stack.append(tag)

        def handle_endtag(self, tag):
            if tag in void:
                return
            assert self.stack and self.stack[-1] == tag, (tag, self.stack[-5:])
            self.stack.pop()

    p = P()
    p.feed(body)
    assert p.stack == []


def test_pages_are_well_formed_and_mark_current_section(env, toml):
    c, *_ = env
    _, body = c.req("GET", "/login")
    _balanced(body)
    c.login()
    for path, current in (("/?period=7d", "/"), ("/rules", "/rules"), ("/accounts", "/accounts"),
                          ("/label?" + urlencode({"account": "uno", "label": "Compras"}), "/")):
        _, body = c.view(path)
        _balanced(body)
        assert f"<a href='{current}' aria-current=page>" in body
        assert body.count("aria-current=page") == 1  # los menús de filtros marcan su opción con aria-current='true'


def test_rules_page_shows_source_badges_and_escapes(env):
    c, state, _ = env
    s = state["app"].load_settings()
    s.rules_dir.mkdir(parents=True, exist_ok=True)
    (s.rules_dir / "uno.toml").write_text('[[rule]]\nmatch = "domain"\nvalue = "x.test"\nlabel = "<b>Compras</b>"\n')
    (s.rules_dir / "uno.learned.toml").write_text('[[rule]]\nmatch = "address"\nvalue = "a@y.test"\nlabel = "Viajes"\n')
    c.login()
    _, body = c.req("GET", "/rules")
    _balanced(body)
    assert "<span class='badge manual'>manual</span>" in body and "<span class='badge learned'>aprendida</span>" in body
    assert "manuales: 1 · aprendidas: 1" in body
    assert "&lt;b&gt;Compras&lt;/b&gt;" in body and "<b>Compras</b>" not in body


# ----- mejoras pequeñas -----

def test_stats_shows_mode_and_account_tiles_filter(env):
    c, *_ = env
    c.login()
    _, body = c.view("/?period=7d")
    assert "Modo simulación" in body and "Modo apply" not in body
    assert "<a class='tile' href='/?period=7d&amp;account=uno'" in body


def test_label_page_period_pills(env):
    c, *_ = env
    c.login()
    _, body = c.view("/label?" + urlencode({"account": "uno", "label": "Compras", "period": "7d"}))
    assert "<a class='on' href='/label?account=uno&amp;label=Compras&amp;period=7d'>" in body
    assert "href='/label?account=uno&amp;label=Compras&amp;period=all'" in body


def test_not_found_page_links_home(env):
    c, *_ = env
    c.login()
    r, body = c.req("GET", "/nada")
    assert r.status == 404 and "<a class='button' href='/'>" in body


# ----- clasificar a mano «Por revisar» -----

@pytest.fixture
def review(env):
    """Entorno con «Por revisar» configurada y dos correos en ella."""
    c, state, v = env
    state["fallback"] = "Por revisar"
    g = state["gmail"]
    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    for uid, sender in ((7, "nuevo@tienda.test"), (8, "otro@banco.test")):
        m = msg(uid, sender, labels=("\\Inbox", "Por revisar"), date=now)
        g.messages[m.uid] = m
    c.login()
    return c, state, g


def _token(body):
    return body.split("name='csrf' value='")[1].split("'")[0]


def _review_form(c, g, uid="7", label="Compras", **extra):
    _, body = c.view("/label?" + urlencode({"account": "uno", "label": "Por revisar", "period": "7d"}))
    return {"csrf": _token(body), "account": "uno", "uid": uid, "msgid": g.messages[uid].msgid,
            "period": "7d", "label": label, **extra}


def test_review_list_offers_label_choice_per_email(review):
    c, state, g = review
    _, body = c.view("/label?" + urlencode({"account": "uno", "label": "Por revisar", "period": "7d"}))
    _balanced(body)
    assert body.count("<form class='review' method='post' action='/review' data-cargando='Clasificando en Gmail…'>") == 2
    assert "<option value='Compras'>Compras</option>" in body
    assert "<option value='Por revisar'>" not in body  # no se ofrece la propia «Por revisar»
    assert "name='regla' value='1'" in body
    # estilo cristal: una tarjeta por correo, con el remitente escapado y su inicial
    assert body.count("<article class='glass review-item'") == 2 and "class='glass-zone'" in body
    assert "<span class='avatar' aria-hidden='true'>N</span>" in body
    assert "<label class='switch'>" in body and "<button class='glass-btn'>Clasificar</button>" in body
    # en otras etiquetas no hay formulario
    _, body = c.view("/label?" + urlencode({"account": "uno", "label": "Compras", "period": "7d"}))
    assert "action='/review'" not in body


def test_review_moves_email_to_chosen_label(review):
    c, state, g = review
    r, _ = c.req("POST", "/review", _review_form(c, g))
    assert r.status == 303
    loc = r.getheader("Location")
    assert loc.startswith("/label?") and "hecho=Compras" in loc and "label=Por+revisar" in loc
    assert ("7", "Compras") in g.stored and ("7", "Por revisar") in g.removed
    assert "Por revisar" not in g.messages["7"].labels and "Compras" in g.messages["7"].labels
    assert g.messages["8"].labels == ["\\Inbox", "Por revisar"]  # el otro, intacto
    _, body = c.view(loc)
    assert "Correo clasificado en «Compras»." in body
    assert "nuevo@tienda.test" not in body  # ya no está en la lista
    s = state["app"].load_settings()
    db = dbm.connect(s.db_path)
    assert db.execute("SELECT label, rule_source, applied FROM messages WHERE msgid='g7'").fetchone() == ("Compras", "manual", 1)
    db.close()
    assert not (s.rules_dir / "uno.toml").exists()  # sin marcar la casilla no se crea regla


def test_review_can_create_sender_rule_once(review):
    from roost.config import load_rules
    c, state, g = review
    r, _ = c.req("POST", "/review", _review_form(c, g, regla="1"))
    assert "regla=nueva" in r.getheader("Location")
    s = state["app"].load_settings()
    [rule] = [x for x in load_rules(s, "uno") if x.source == "manual"]
    assert (rule.kind, rule.value, rule.label) == ("address", "nuevo@tienda.test", "Compras")
    # otro correo del mismo remitente: la regla no se duplica
    g.messages["9"] = msg(9, "nuevo@tienda.test", labels=("\\Inbox", "Por revisar"),
                          date=g.messages["7"].date)
    r, _ = c.req("POST", "/review", _review_form(c, g, uid="9", regla="1"))
    assert "regla=ya" in r.getheader("Location")
    assert len([x for x in load_rules(s, "uno") if x.source == "manual"]) == 1
    _, body = c.view(r.getheader("Location"))
    assert "Ya había una regla manual" in body


def test_review_rejects_bad_requests(review):
    c, state, g = review
    form = _review_form(c, g)
    r, _ = c.req("POST", "/review", {**form, "csrf": "falso"})
    assert r.status == 403
    for bad, why in (({"label": "Inventada"}, "no existe en Gmail"),
                     ({"label": "Por revisar"}, "no se puede elegir"),
                     ({"label": "[Gmail]/Spam"}, "no válida"),
                     ({"msgid": "otro"}, "ha cambiado"),
                     ({"uid": "99"}, "ya no está"),
                     ({"uid": "7 OR 1"}, "no válido")):
        r, _ = c.req("POST", "/review", {**form, **bad})
        loc = r.getheader("Location")
        assert r.status == 303 and "aviso=" in loc, bad
        _, body = c.view(loc)
        assert why in body and "msg error" in body, (bad, why)
    assert g.stored == [] and g.removed == []  # no se ha tocado nada


def test_review_gmail_failure_is_reported(review):
    c, state, g = review
    form = _review_form(c, g)
    state["fail"] = True
    r, _ = c.req("POST", "/review", form)
    state["fail"] = False
    _, body = c.view(r.getheader("Location"))
    assert "No se pudo clasificar en Gmail" in body


def test_review_needs_session(env):
    c, *_ = env
    r, _ = c.req("POST", "/review", {"account": "uno", "uid": "1", "label": "Compras"})
    assert r.status == 303 and r.getheader("Location") == "/login"


def test_review_refreshes_cached_stats(review):
    c, state, g = review
    c.view("/?period=7d")
    opens = state["opens"]
    c.req("POST", "/review", _review_form(c, g))
    c.view("/?period=7d")
    assert state["opens"] > opens + 1  # clasificar abrió Gmail y las estadísticas volvieron a leerlo


def test_review_list_empty_and_escaped(review):
    c, state, g = review
    g.messages["7"].sender_display = "<b>Tienda</b>"
    g.messages["7"].subject = "<script>x</script>"
    _, body = c.view("/label?" + urlencode({"account": "uno", "label": "Por revisar", "period": "7d"}))
    _balanced(body)
    assert "&lt;b&gt;Tienda&lt;/b&gt;" in body and "<b>Tienda</b>" not in body
    assert "&lt;script&gt;x&lt;/script&gt;" in body
    for uid in ("7", "8"):
        g.messages[uid].labels.remove("Por revisar")
    _, body = c.view("/label?" + urlencode({"account": "uno", "label": "Por revisar", "period": "7d"}))
    assert "Nada por revisar" in body and "action='/review'" not in body


def test_glass_styles_have_fallbacks():
    from importlib import resources
    css = resources.files("roost.web").joinpath("style.css").read_text()
    assert "-webkit-backdrop-filter" in css and "@supports not" in css
    assert "prefers-reduced-transparency" in css


# ----- Liquid Glass -----

def test_assets_versioned_so_updates_never_mix_old_css(env):
    """El HTML enlaza style.css y app.js con la huella de su contenido: tras actualizar, el
    navegador no puede usar la hoja vieja de su caché con el HTML nuevo."""
    import hashlib
    from importlib import resources
    c, *_ = env
    _, body = c.req("GET", "/login")
    css = resources.files("roost.web").joinpath("style.css").read_bytes()
    href = f"/style.css?v={hashlib.sha256(css).hexdigest()[:12]}"
    assert f"<link rel='stylesheet' href='{href}'>" in body
    r, _ = c.req("GET", href)
    assert r.status == 200 and "immutable" in r.getheader("Cache-Control")
    r, _ = c.req("GET", "/style.css?v=vieja")
    assert r.status == 200 and r.getheader("Cache-Control") == "max-age=3600"


def test_no_inline_styles_or_scripts_on_any_page(env, toml):
    c, *_ = env
    _, body = c.req("GET", "/login")
    pages = [body]
    c.login()
    for path in ("/?period=7d", "/rules", "/accounts",
                 "/label?" + urlencode({"account": "uno", "label": "Compras"})):
        pages.append(c.view(path)[1])
    from html.parser import HTMLParser

    class Attrs(HTMLParser):
        found = []

        def handle_starttag(self, tag, attrs):
            names = dict(attrs)
            assert tag != "style" and "style" not in names, tag
            assert not any(n.startswith("on") for n in names), (tag, names)  # ni onclick= ni similares
            if tag == "script":
                assert names.get("src", "").startswith("/app.js?v="), names
            self.found.append(tag)

    for body in pages:
        Attrs().feed(body)


def _css_vars():
    from importlib import resources
    css = resources.files("roost.web").joinpath("style.css").read_text()
    root = css[css.index(":root{"):css.index("}", css.index(":root{"))]
    return css, dict(re.findall(r"--([\w-]+):(#[0-9A-Fa-f]{6})", root))


def _contrast(a, b):
    def lum(c):
        f = lambda x: x / 255 / 12.92 if x / 255 <= 0.04045 else ((x / 255 + 0.055) / 1.055) ** 2.4  # noqa: E731
        r, g, bl = map(f, c)
        return 0.2126 * r + 0.7152 * g + 0.0722 * bl
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_text_contrast_wcag_aa_on_lightest_glass():
    """Texto sobre el cristal más claro posible (encima de la luz azul de fondo y con el brillo
    de arriba) y blanco sobre los degradados de botones y pestañas: al menos 4,5:1."""
    css, v = _css_vars()
    rgb = lambda h: tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))  # noqa: E731
    over = lambda top, a, base: tuple(b + a * (t - b) for t, b in zip(top, base))  # noqa: E731
    # La luz de fondo más clara (azul del logo aclarado, .42) bajo el cristal: lo que se supone abajo.
    assert "rgba(70,105,170,.42)" in css and "--glass:rgba(22,29,46,.55)" in css
    glass = over((22, 29, 46), 0.55, over((70, 105, 170), 0.42, rgb(v["bg"])))
    lightest = over((255, 255, 255), 0.11, glass)
    for name in ("txt", "mut", "dim", "acc", "ok", "warn", "err"):
        assert _contrast(rgb(v[name]), lightest) >= 4.5, name
    for name in ("acc-a", "acc-b"):  # con el brillo del botón (0,14) donde va el texto
        assert _contrast((255, 255, 255), over((255, 255, 255), 0.14, rgb(v[name]))) >= 4.5, name
    # Lo elegido va en blanco con texto marino del logo (pestaña activa, filtro, opción del menú).
    assert v["logo"] == "#101D37" and "color:var(--logo);background:linear-gradient(180deg,#fff,#E3E9F4)" in css
    assert _contrast(rgb(v["logo"]), rgb("#E3E9F4")) >= 4.5


def test_reduced_transparency_and_motion():
    css, _ = _css_vars()
    rt = css[css.index("@media(prefers-reduced-transparency:reduce)"):]
    assert "body::before{display:none}" in rt and "backdrop-filter:none" in rt
    rm = css[css.index("@media(prefers-reduced-motion:reduce){\n  body::before"):]
    assert "animation:none!important" in rm and "transition:none!important" in rm
    assert "backdrop-filter:var(--blur)" in css and "-webkit-backdrop-filter:var(--blur)" in css
    assert "@supports not" in css


# ---------- Orden por carpetas, «Por revisar» arriba, 24 h por defecto, precarga ----------

def test_label_table_and_tree_pin_review_on_top():
    from roost.web.server import label_table, label_tree
    by_label = [("Ocio/Apps", 50), ("Finanzas/Bancos", 9), ("Finanzas", 2), ("Por revisar", 3),
                ("Finanzas/Bancos/PayPal", 4), ("Compras", 7)]
    table = label_table("uno", by_label, "24h", "Por revisar")
    assert table.index("Por revisar") < table.index("Ocio/Apps")  # arriba aunque tenga menos
    assert "<tr class='pin'>" in table
    tree = label_tree("uno", by_label, "24h", "Por revisar")
    assert tree.index("Por revisar") < tree.index("Compras") < tree.index("Finanzas") < tree.index("Ocio")
    # «Finanzas» es carpeta: suma la suya y las de dentro (2 + 9 + 4) y lleva desplegable.
    assert "<summary class='trow'><span class='tn'><a href='/label?account=uno&amp;label=Finanzas&amp;period=24h'>" \
           "Finanzas</a></span><span class='num sum' title='Esta carpeta y sus subcarpetas'>15</span>" in tree
    # «Ocio» no existe como etiqueta: sin enlace, pero agrupa a «Ocio/Apps».
    assert "<span class='tn'><span>Ocio</span></span>" in tree
    assert "label=Finanzas%2FBancos%2FPayPal" in tree and ">PayPal</a>" in tree
    assert tree.count("<details>") == 3  # Finanzas, Finanzas/Bancos y Ocio


def test_stats_default_24h_and_order_pills(env):
    c, state, _ = env
    c.login()
    _, body = c.view("/")
    assert c.last_json["datos"]["periodo"] == "24h" and c.last_json["datos"]["orden"] == "carpetas"
    assert "<ul class='tree'>" in body  # por defecto, por carpetas
    assert "<a class='on' href='/?period=24h'>24 horas</a>" in body
    assert ("<span class='lbl'>Orden</span><a class='on' href='/?period=24h'>Carpetas</a>"
            "<a class='' href='/?period=24h&amp;orden=cantidad'>Cantidad</a>"
            "<a class='' href='/?period=24h&amp;orden=recientes'>Más reciente</a>") in body
    _, body = c.view("/?period=7d&orden=cantidad")
    assert "<ul class='tree'>" not in body and c.last_json["datos"]["orden"] == "cantidad"
    assert "href='/?period=30d&amp;orden=cantidad'" in body  # el orden se mantiene al cambiar de periodo


def test_stats_order_most_recent(env):
    c, state, _ = env
    g = state["gmail"]
    g.messages["40"] = msg(40, "a@x.test", labels=("Viejas",), date="Mon, 07 Dec 2026 10:00:00 +0000")
    g.messages["41"] = msg(41, "a@x.test", labels=("Viejas",), date="Tue, 08 Dec 2026 10:00:00 +0000")
    g.messages["42"] = msg(42, "a@x.test", labels=("Nueva",), date="Tue, 15 Dec 2026 11:30:00 +0000")
    c.login()
    _, body = c.view("/?period=all&orden=recientes")
    card = body.split("<div class='grid'>")[1]
    # Nueva (15/12) antes que Viejas (08/12) aunque Viejas tenga más correos; se ve la fecha del último.
    assert card.index(">Nueva</a>") < card.index(">Viejas</a>")
    assert ">Viejas</a> <small class='when'>08/12 10:00</small>" in card


def test_prefetch_loads_every_period_with_one_connection_at_a_time():
    from roost.config import Account
    opened, active, peak = [], [0], [0]
    lock = threading.Lock()
    g = FakeGmail([msg(1, "a@x.test", labels=("Compras",))])

    class Conn:
        def __enter__(self):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            opened.append(1)
            return g

        def __exit__(self, *a):
            with lock:
                active[0] -= 1

    ls = live.LiveStats()
    acc = Account("uno", "uno@example.test")
    periods = {k: None for k, _ in stats.PERIODS}
    for t in ls.prefetch([acc], periods, lambda a: Conn()):
        t.join(5)
    assert len(opened) == len(periods) and peak[0] == 1

    before = len(opened)
    for t in ls.prefetch([acc], periods, lambda a: Conn()):
        t.join(5)
    assert len(opened) == before  # todo en caché: no vuelve a Gmail
    got = ls.get([acc], "7d", None, lambda a: Conn())
    assert got[0].by_label == [("Compras", 1)] and len(opened) == before


def test_stats_page_starts_prefetch(env):
    c, state, _ = env
    state["app"].prefetch = True
    c.login()
    c.view("/?period=24h")
    deadline = datetime.now().timestamp() + 5
    while datetime.now().timestamp() < deadline and state["opens"] < len(stats.PERIODS):
        threading.Event().wait(0.05)
    assert state["opens"] == len(stats.PERIODS)  # 24 h para la página + los otros 5 de fondo
    opens = state["opens"]
    c.view("/?period=year")
    assert state["opens"] == opens  # ya precargado: sale de la caché


# ---------- Cambiar la etiqueta de los correos marcados ----------

@pytest.fixture
def casa(env):
    c, state, v = env
    g = state["gmail"]
    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    for uid, sender in ((5, "info@robot.test"), (6, "news@sensor.test"), (9, "otro@casa.test")):
        g.messages[str(uid)] = msg(uid, sender, labels=("\\Inbox", "Casa/Domótica"), date=now)
    c.login()
    return c, state, g


def _move_form(c, g, uids, label="Compras", **extra):
    _, body = c.view("/label?" + urlencode({"account": "uno", "label": "Casa/Domótica", "period": "7d"}))
    token = _token(body)
    return [("csrf", token), ("account", "uno"), ("from", "Casa/Domótica"), ("period", "7d"), ("label", label),
            *[("m", f"{u}:{g.messages[u].msgid}") for u in uids], *extra.items()]


def test_label_list_offers_checkboxes_and_move_form(casa):
    c, state, g = casa
    _, body = c.view("/label?" + urlencode({"account": "uno", "label": "Casa/Domótica", "period": "7d"}))
    assert "<form id='mover' class='bulk' method='post' action='/move' data-cargando='Cambiando etiquetas en Gmail…'>" in body
    assert "<input type='checkbox' name='m' value='5:g5' form='mover'" in body
    assert "data-todos='m'" in body
    opts = body.split("<form id='mover'")[1].split("</select>")[0]
    assert "<option value='Compras'>" in opts and "<option value='Casa/Domótica'>" not in opts  # no se ofrece la misma


def test_move_selected_emails_to_other_label(casa):
    c, state, g = casa
    r, _ = c.req("POST", "/move", _move_form(c, g, ["5", "6"]))
    loc = r.getheader("Location")
    assert r.status == 303 and "movidos=2" in loc and "label=Casa%2FDom" in loc
    for u in ("5", "6"):
        assert "Compras" in g.messages[u].labels and "Casa/Domótica" not in g.messages[u].labels
    assert g.messages["9"].labels == ["\\Inbox", "Casa/Domótica"]  # el no marcado, intacto
    _, body = c.view(loc)
    assert "2 correos movidos a «Compras»." in body
    assert "info@robot.test" not in body and "otro@casa.test" in body
    assert not (state["app"].load_settings().rules_dir / "uno.toml").exists()


def test_move_can_create_rules_for_senders(casa):
    from roost.config import load_rules
    c, state, g = casa
    r, _ = c.req("POST", "/move", _move_form(c, g, ["5", "6"], regla="1"))
    assert "reglas=2" in r.getheader("Location")
    s = state["app"].load_settings()
    assert {(x.value, x.label) for x in load_rules(s, "uno")} == {("info@robot.test", "Compras"),
                                                                   ("news@sensor.test", "Compras")}


@pytest.mark.parametrize("change,why", [
    ({"no_items": True}, "Elige al menos un correo"),
    ({"label": "Casa/Domótica"}, "no se puede elegir"),
    ({"label": "NoExiste"}, "no existe en Gmail"),
    ({"bad_msgid": True}, "ha cambiado"),
])
def test_move_rejects_bad_requests_without_touching_gmail(casa, change, why):
    c, state, g = casa
    form = _move_form(c, g, ["5", "6"], label=change.get("label", "Compras"))
    if change.get("no_items"):
        form = [f for f in form if f[0] != "m"]
    if change.get("bad_msgid"):
        form = [("m", "6:otro") if f == ("m", "6:g6") else f for f in form]
    r, _ = c.req("POST", "/move", form)
    loc = r.getheader("Location")
    assert r.status == 303 and "aviso=" in loc
    assert why in html.unescape(urlparse_q(loc)["aviso"][0])
    assert g.stored == [] and g.removed == []


def urlparse_q(loc):
    from urllib.parse import parse_qs, urlparse
    return parse_qs(urlparse(loc).query)


def test_move_needs_csrf(casa):
    c, state, g = casa
    form = [("csrf" if k == "csrf" else k, "falso" if k == "csrf" else v) for k, v in _move_form(c, g, ["5"])]
    r, _ = c.req("POST", "/move", form)
    assert r.status == 403 and g.stored == []


# ---------- Orden de los correos en la lista de una etiqueta ----------

def test_sort_mails_orders():
    from roost.web.server import sort_mails
    a = msg(1, "zeta@x.test", date="Mon, 14 Dec 2026 10:00:00 +0000", subject="Re: Factura")
    b = msg(2, "ana@x.test", date="Tue, 15 Dec 2026 09:00:00 +0000", subject="pedido enviado")
    c = msg(3, "Bea <bea@x.test>", date="Sun, 13 Dec 2026 08:00:00 +0000", subject="Aviso")
    c.sender, c.sender_display = "bea@x.test", "Bea <bea@x.test>"

    def uids(order):
        ms = [a, b, c]
        sort_mails(ms, order)
        return [m.uid for m in ms]

    assert uids("recientes") == ["2", "1", "3"]
    assert uids("antiguos") == ["3", "1", "2"]
    assert uids("remitente") == ["2", "3", "1"]  # ana, Bea (por el nombre), zeta
    assert uids("asunto") == ["3", "1", "2"]  # Aviso, (Re:) Factura, pedido


def test_label_list_order_pills_and_kept_after_move(casa):
    c, state, g = casa
    g.messages["5"].subject, g.messages["6"].subject, g.messages["9"].subject = "Zeta", "Alfa", "Media"
    q = {"account": "uno", "label": "Casa/Domótica", "period": "7d"}
    _, body = c.view("/label?" + urlencode(q))
    assert c.last_json["datos"]["orden"] == "recientes"
    assert "<span class='lbl'>Orden</span>" in body and ">Más antiguos</a>" in body
    _, body = c.view("/label?" + urlencode({**q, "orden": "asunto"}))
    assert body.index(">Alfa<") < body.index(">Media<") < body.index(">Zeta<")
    assert "href='/label?account=uno&amp;label=Casa%2FDom%C3%B3tica&amp;period=30d&amp;orden=asunto'" in body
    assert "<input type='hidden' name='orden' value='asunto'>" in body
    form = _move_form(c, g, ["5"]) + [("orden", "asunto")]
    r, _ = c.req("POST", "/move", form)
    assert "orden=asunto" in r.getheader("Location")


def test_label_list_bad_order_falls_back_to_recent(casa):
    c, *_ = casa
    c.view("/label?" + urlencode({"account": "uno", "label": "Casa/Domótica", "period": "7d", "orden": "<x>"}))
    assert c.last_json["datos"]["orden"] == "recientes"


# ---------- Aplicar la regla a los correos anteriores (en segundo plano) ----------

def test_backfill_run_labels_only_that_exact_sender():
    from roost.backfill import Backfill, run
    g = FakeGmail([msg(1, "nuevo@tienda.test", labels=("\\Inbox",)),
                   msg(2, "nuevo@tienda.test", labels=("Por revisar",)),
                   msg(3, "nuevo@tienda.test", labels=("Compras",)),  # ya la tenía
                   msg(4, "xnuevo@tienda.test", labels=("Por revisar",)),  # from: lo encuentra, pero no es él
                   msg(5, "otro@x.test", labels=("Por revisar",))])
    job = Backfill("uno", "nuevo@tienda.test", "Compras", "Por revisar")
    run(job, g)
    assert job.found == job.changed == 2
    assert g.messages["1"].labels == ["\\Inbox", "Compras"]
    assert g.messages["2"].labels == ["Compras"]
    assert g.messages["4"].labels == ["Por revisar"] and g.messages["5"].labels == ["Por revisar"]
    assert g.readonly is False and g.selected == "ALL"


def test_backfill_queue_runs_in_background_and_reports():
    from roost.backfill import Backfill, BackfillQueue
    g = FakeGmail([msg(1, "a@x.test", labels=("\\Inbox",))])
    done = []
    q = BackfillQueue(on_done=done.append)
    job = q.add(Backfill("uno", "a@x.test", "Compras"), lambda: g)
    q.wait(5)
    assert job.state == "hecho" and job.changed == 1 and done == [job]
    assert q.jobs() == [job]

    def broken():
        raise OSError("sin red")
    bad = q.add(Backfill("uno", "a@x.test", "Compras"), broken)
    q.wait(5)
    assert bad.state == "error" and bad.error and q.jobs()[0] is bad
    with pytest.raises(ValueError):
        q.add(Backfill("uno", 'a"b@x.test', "Compras"), lambda: g)  # nada raro en la búsqueda de Gmail


def _add_past(g):
    for uid, labels in ((20, ("\\Inbox",)), (21, ("Por revisar",)), (22, ("Facturas",))):
        g.messages[str(uid)] = msg(uid, "nuevo@tienda.test", labels=labels, date="Mon, 01 Jun 2026 10:00:00 +0000")


def test_review_offers_past_switch(review):
    c, state, g = review
    _, body = c.view("/label?" + urlencode({"account": "uno", "label": "Por revisar", "period": "7d"}))
    card = body.split("<article")[1]
    assert card.index("name='regla'") < card.index("name='pasados'") < card.index("Clasificar</button>")


def test_review_rule_applied_to_past_emails_in_background(review):
    c, state, g = review
    _add_past(g)
    r, _ = c.req("POST", "/review", _review_form(c, g, regla="1", pasados="1"))
    loc = r.getheader("Location")
    assert "regla=nueva" in loc and "pasados=1" in loc
    state["app"].backfill.wait(5)
    assert g.messages["20"].labels == ["\\Inbox", "Compras"]
    assert g.messages["21"].labels == ["Compras"]  # se le quita «Por revisar»
    assert g.messages["22"].labels == ["Facturas", "Compras"]  # las demás etiquetas se quedan
    assert g.messages["8"].labels == ["\\Inbox", "Por revisar"]  # otro remitente: intacto
    _, body = c.view(loc)
    assert "Aplicando la regla a los correos anteriores de ese remitente en segundo plano." in body
    _, body = c.req("GET", "/rules")
    assert "Reglas aplicadas a correos anteriores" in body and "nuevo@tienda.test" in body
    assert "<span class='badge yes'>hecho</span>" in body


def test_past_switch_needs_create_rule(review):
    c, state, g = review
    _add_past(g)
    r, _ = c.req("POST", "/review", _review_form(c, g, pasados="1"))  # sin «Crear regla»
    assert "pasados" not in r.getheader("Location")
    assert state["app"].backfill.jobs() == []
    assert g.messages["20"].labels == ["\\Inbox"]


def test_move_rule_applied_to_past_emails(casa):
    c, state, g = casa
    g.messages["30"] = msg(30, "info@robot.test", labels=("Casa/Domótica",), date="Mon, 01 Jun 2026 10:00:00 +0000")
    r, _ = c.req("POST", "/move", _move_form(c, g, ["5"], regla="1", pasados="1"))
    assert "pasados=1" in r.getheader("Location")
    state["app"].backfill.wait(5)
    assert g.messages["30"].labels == ["Compras"]  # sale de la etiqueta de la que se movía


# ---------- Filtros en una línea (móvil) y orden de las cuentas ----------

def test_filter_bar_one_row_of_glass_menus(env):
    """En el móvil, los filtros son menús propios (<details> con enlaces), no el selector del sistema."""
    c, *_ = env
    c.login()
    _, body = c.view("/?period=7d&orden=cantidad")
    bar = body.split("<div class='filterbar n3' role='group' aria-label='Filtros'>")[1].split("</div></details></div>")[0]
    assert "<select" not in bar and bar.count("<details class='dd'>") == 3
    # No puede ir dentro de un <nav>: en el móvil «nav» lleva overflow y recortaba el menú abierto.
    assert "<nav class='filterbar" not in body
    css = c.req("GET", "/style.css")[1]
    assert ".filterbar{overflow" not in css and ".dd{overflow" not in css
    assert "<span class='lbl'>Periodo</span><span class='val'>7 días</span></summary>" in bar
    assert "<span class='lbl'>Cuenta</span><span class='val'>Todas</span>" in bar
    assert "<a href='/?period=7d&amp;orden=cantidad' aria-current='true'>7 días</a>" in bar
    assert "<a href='/?period=30d&amp;orden=cantidad'>30 días</a>" in bar
    assert "<a href='/?period=7d&amp;account=uno&amp;orden=cantidad'>uno</a>" in bar
    assert "<a href='/?period=7d'>Carpetas</a>" in bar  # el orden por defecto no va en la URL
    _, body = c.view("/label?" + urlencode({"account": "uno", "label": "Compras", "period": "7d", "orden": "asunto"}))
    bar = body.split("<div class='filterbar n2' role='group' aria-label='Filtros'>")[1].split("</div></details></div>")[0]
    assert "<span class='val'>Asunto</span>" in bar and "account=uno" in bar and "label=Compras" in bar
    assert "uno · 7 días · mostrando" in body
    _, js = c.req("GET", "/app.js")
    assert "details.dd[open]" in js and "Escape" in js


def _account_order_form(c):
    _, body = c.req("GET", "/accounts")
    return _token(body)


def test_accounts_can_be_reordered_and_stats_follow(env):
    c, state, _ = env
    state["more_accounts"] = ["dos", "tres"]
    c.login()
    _, body = c.req("GET", "/accounts")
    assert body.index(">uno<") < body.index(">dos<") < body.index(">tres<")
    assert "aria-label='Subir tres'" in body and "aria-label='Subir uno'" not in body  # la primera no sube
    token = _token(body)
    r, _ = c.req("POST", "/accounts/order", {"csrf": token, "account": "tres", "dir": "up"})
    assert r.status == 303 and r.getheader("Location") == "/accounts"
    c.req("POST", "/accounts/order", {"csrf": token, "account": "tres", "dir": "up"})
    _, body = c.req("GET", "/accounts")
    assert body.index(">tres<") < body.index(">uno<") < body.index(">dos<")
    _, body = c.view("/?period=7d")
    tiles = body.split("<div class='tiles'>")[1]
    assert tiles.index("<span>tres</span>") < tiles.index("<span>uno</span>") < tiles.index("<span>dos</span>")
    accp = body.split("<span class='lbl'>Cuenta</span>")[1]
    assert accp.index(">tres<") < accp.index(">uno<")
    assert [x["cuenta"] for x in c.last_json["datos"]["cuentas"]] == ["tres", "uno", "dos"]
    # Bajar la última o subir la primera no cambia nada; una cuenta que no existe, tampoco.
    for acc, d in (("tres", "up"), ("dos", "down"), ("nadie", "up")):
        c.req("POST", "/accounts/order", {"csrf": token, "account": acc, "dir": d})
    assert [x["cuenta"] for x in c.view("/?period=7d") and c.last_json["datos"]["cuentas"]] == ["tres", "uno", "dos"]


def test_account_order_needs_csrf_and_session(env):
    c, state, _ = env
    state["more_accounts"] = ["dos"]
    r, _ = c.req("POST", "/accounts/order", {"csrf": "x", "account": "dos", "dir": "up"})
    assert r.status == 303 and r.getheader("Location") == "/login"
    c.login()
    r, _ = c.req("POST", "/accounts/order", {"csrf": "falso", "account": "dos", "dir": "up"})
    assert r.status == 403
    _, body = c.req("GET", "/accounts")
    assert body.index(">uno<") < body.index(">dos<")


def test_new_account_not_in_saved_order_goes_last(env):
    c, state, _ = env
    state["more_accounts"] = ["dos"]
    c.login()
    _, body = c.req("GET", "/accounts")
    c.req("POST", "/accounts/order", {"csrf": _token(body), "account": "dos", "dir": "up"})
    state["more_accounts"] = ["dos", "nueva"]
    _, body = c.req("GET", "/accounts")
    assert body.index(">dos<") < body.index(">uno<") < body.index(">nueva<")


def test_label_dates_only_fetched_for_most_recent_order(env):
    """La fecha del último correo de cada etiqueta cuesta una consulta más por etiqueta: solo con «Más reciente»."""
    c, state, _ = env
    g = state["gmail"]
    calls = []
    orig = g.fetch
    g.fetch = lambda uids, *a, **k: (calls.append(list(uids)), orig(uids, *a, **k))[1]
    c.login()
    c.view("/?period=all")
    c.view("/?period=all&orden=cantidad")
    assert calls == []
    c.view("/?period=all&orden=recientes")
    assert calls  # ahora sí


# ---------- Abrir un correo en Gmail ----------

def test_gmail_link_format():
    from roost.web.server import gmail_link
    assert gmail_link("a.b+x@example.test", "1700000000000000001") == \
        "https://mail.google.com/mail/?authuser=a.b%2Bx@example.test&nomobile=1#all/" + format(1700000000000000001, "x")
    assert gmail_link("a@example.test", "") == "" and gmail_link("a@example.test", "abc") == ""


def test_review_cards_and_label_rows_open_in_gmail(env, review):
    c, state, _ = env
    c.login()
    g = state["gmail"]
    for i, m in enumerate(g.messages.values()):  # en Gmail el X-GM-MSGID es un número (el falso usa «g7»)
        m.msgid = str(1700000000000000000 + i)
    _, body = c.view("/label?" + urlencode({"account": "uno", "label": "Por revisar", "period": "all"}))
    some = next(m for m in g.messages.values() if "Por revisar" in m.labels)
    href = f"https://mail.google.com/mail/?authuser=uno@example.test&amp;nomobile=1#all/{int(some.msgid):x}"
    assert f"<a class='open-gmail' href='{href}' target='_blank' rel='noopener noreferrer'>Abrir en Gmail" in body
    _, body = c.view("/label?" + urlencode({"account": "uno", "label": "Compras", "period": "all"}))
    m = next(m for m in g.messages.values() if "Compras" in m.labels)
    assert (f"<a class='open-gmail-link' href='https://mail.google.com/mail/?authuser=uno@example.test&amp;nomobile=1#all/{int(m.msgid):x}' "
            "target='_blank' rel='noopener noreferrer' title='Abrir en Gmail'>") in body


# ---------- Gmail responde OK a -X-GM-LABELS y no quita «Por revisar» ----------

def test_review_removes_review_label_even_when_gmail_ignores_the_store(review):
    """Pasó de verdad: el correo quedó con «Personal/Fútbol» y «Por revisar» y volvió a la lista."""
    c, state, g = review
    g.sticky_remove = True
    r, _ = c.req("POST", "/review", _review_form(c, g))
    assert "hecho=Compras" in r.getheader("Location")
    assert g.messages["7"].labels == ["\\Inbox", "Compras"]  # sin «Por revisar»
    assert g.dropped == [("g7", "Por revisar")]  # quitada por la carpeta, como documenta Gmail
    assert g.messages["8"].labels == ["\\Inbox", "Por revisar"]  # el otro, intacto


def test_review_reports_when_review_label_cannot_be_removed(review):
    c, state, g = review
    g.sticky_remove, g.drop_works = True, False
    r, _ = c.req("POST", "/review", _review_form(c, g))
    loc = r.getheader("Location")
    assert "aviso=" in loc and "hecho=" not in loc
    _, body = c.view(loc)
    assert "pero no le ha quitado «Por revisar»" in body and "msg error" in body
    # La etiqueta nueva sí está, y queda apuntado en la base de datos.
    assert "Compras" in g.messages["7"].labels
    s = state["app"].load_settings()
    db = dbm.connect(s.db_path)
    assert db.execute("SELECT label FROM messages WHERE msgid='g7'").fetchone() == ("Compras",)
    db.close()


def test_review_does_not_expunge_from_last_visible_folder(review):
    """Si el correo ya no está en Recibidos y su etiqueta nueva no se ve por IMAP, no se toca la
    carpeta: Gmail podría aplicarle su ajuste de borrado."""
    c, state, g = review
    g.sticky_remove = True
    g.messages["7"].labels.remove("\\Inbox")
    form = _review_form(c, g)
    real = g.list_labels
    calls = []
    # 1.ª llamada (comprobar que «Compras» existe en Gmail): normal; después, «Compras» oculta en IMAP.
    g.list_labels = lambda: (calls.append(1), real() if len(calls) == 1 else [x for x in real() if x != "Compras"])[1]
    c.req("POST", "/review", form)
    assert g.dropped == [] and "Por revisar" in g.messages["7"].labels


def test_backfill_run_also_drops_label_gmail_did_not_remove():
    from roost.backfill import Backfill, run
    g = FakeGmail([msg(2, "nuevo@tienda.test", labels=("\\Inbox", "Por revisar"))])
    g.sticky_remove = True
    job = Backfill("uno", "nuevo@tienda.test", "Compras", "Por revisar")
    run(job, g)
    assert g.messages["2"].labels == ["\\Inbox", "Compras"] and g.dropped == [("g2", "Por revisar")]


# ---------- Estadísticas por partes: cada cuenta aparece en cuanto llega ----------

def test_home_asks_for_stats_in_parts(env):
    c, state, _ = env
    c.login()
    _, body = c.req("GET", "/?period=30d")
    assert "data-api='/api/estadisticas?period=30d'" in body and "data-partes='1'" in body
    _, js = c.req("GET", "/app.js")
    for needed in ("partes=1", ".card.pendiente[data-api]", "data-total-general", "replaceWith"):
        assert needed in js, needed


def test_stats_in_parts_do_not_wait_for_gmail_and_each_account_comes_later(env):
    import time
    c, state, _ = env
    state["more_accounts"] = ["dos"]
    c.login()
    state["gate"] = gate = threading.Event()  # Gmail "colgado"
    t0 = time.monotonic()
    r, data = c.req("GET", "/api/estadisticas?period=30d&partes=1")
    assert time.monotonic() - t0 < 1 and r.status == 200
    j = json.loads(data)
    assert [x["pendiente"] for x in j["datos"]["cuentas"]] == [True, True]
    html_ = j["html"]
    _balanced(html_)
    # una tarjeta por cuenta con la animación de Roost dentro y la ruta para pedirla luego
    assert html_.count("class='card pendiente'") == 2 and html_.count("class='loader mini'") == 2
    assert "data-api='/api/cuenta?account=uno&amp;period=30d&amp;orden=carpetas'" in html_
    assert "<b data-total-general>…</b>" in html_ and html_.count("data-pendiente='1'") == 2
    assert "Clasificados por Roost" in html_  # lo local sale ya
    gate.set()
    r, data = c.req("GET", "/api/cuenta?account=uno&period=30d&orden=carpetas")
    j = json.loads(data)
    assert r.status == 200 and j["datos"]["total"] == 1 and not j["datos"]["pendiente"]
    assert j["html"].startswith("<div class='card' data-cuenta='uno'>") and "Compras" in j["html"]
    assert "data-total='1'" in j["tile"] and "data-pendiente" not in j["tile"]
    _wait_until(lambda: not state["app"].live._inflight)
    # ya en caché: sale directamente, sin tarjeta pendiente
    _, data = c.req("GET", "/api/estadisticas?period=30d&partes=1&account=uno")
    j = json.loads(data)
    assert "pendiente" not in j["html"].split("Clasificados por Roost")[0] and j["datos"]["total"] == 1


def test_account_api_rejects_unknown_account_and_reports_timeouts(env):
    c, state, _ = env
    c.login()
    _, data = c.req("GET", "/api/cuenta?account=nadie")
    assert "Cuenta no válida" in json.loads(data)["html"]
    state["app"].deadline = 0.2
    state["gate"] = gate = threading.Event()
    _, data = c.req("GET", "/api/cuenta?account=uno&period=7d")
    gate.set()
    j = json.loads(data)
    assert j["datos"]["tiempo_agotado"] and "Reintentar" in j["html"] and "data-total" not in j["tile"]


# ---------- Clasificar y mover en segundo plano (app.js) ----------

JSON_HEADERS = {"Accept": "application/json"}


def _task(c, data, app):
    j = json.loads(data)
    assert j["estado"] in ("pendiente", "en curso", "hecho") and j["tarea"]
    app.tareas.wait(5)
    r, data = c.req("GET", "/api/tarea?id=" + j["tarea"])
    return r, json.loads(data)


def test_review_from_js_answers_at_once_and_runs_in_background(review):
    c, state, g = review
    form = _review_form(c, g, regla="1")
    state["gate"] = gate = threading.Event()  # Gmail lento: la respuesta no lo espera
    r, data = c.req("POST", "/review", form, JSON_HEADERS)
    assert r.status == 202 and "Compras" not in g.messages["7"].labels  # respondió sin esperar a Gmail
    gate.set()
    r, t = _task(c, data, state["app"])
    assert r.status == 200 and t["estado"] == "hecho"
    assert t["mensaje"] == ("Correo clasificado en «Compras». Regla creada: los próximos correos de ese "
                            "remitente irán a «Compras».")
    assert "Compras" in g.messages["7"].labels and "Por revisar" not in g.messages["7"].labels


def test_review_from_js_reports_errors(review):
    c, state, g = review
    form = _review_form(c, g)
    _, data = c.req("POST", "/review", {**form, "msgid": "otro"}, JSON_HEADERS)
    _, t = _task(c, data, state["app"])
    assert t["estado"] == "error" and "ha cambiado" in t["mensaje"]
    state["fail"] = True
    _, data = c.req("POST", "/review", form, JSON_HEADERS)
    _, t = _task(c, data, state["app"])
    state["fail"] = False
    assert t["estado"] == "error" and t["mensaje"] == "No se pudo clasificar en Gmail. Inténtalo de nuevo."
    assert g.stored == []


def test_review_from_js_needs_session_and_csrf(review):
    c, state, g = review
    form = _review_form(c, g)
    r, data = c.req("POST", "/review", {**form, "csrf": "falso"}, JSON_HEADERS)
    assert r.status == 403 and "caducado" in json.loads(data)["error"]
    c.cookie = None
    r, data = c.req("POST", "/review", form, JSON_HEADERS)
    assert r.status == 401 and json.loads(data)["redirect"] == "/login"
    r, data = c.req("GET", "/api/tarea?id=x")
    assert r.status == 401


def test_unknown_task(review):
    c, *_ = review
    r, data = c.req("GET", "/api/tarea?id=no-existe")
    assert r.status == 404 and json.loads(data)["estado"] == "error"


def test_move_from_js_runs_in_background_with_rule_and_past(casa):
    c, state, g = casa
    g.messages["30"] = msg(30, "info@robot.test", labels=("Casa/Domótica",), date="Mon, 01 Jun 2026 10:00:00 +0000")
    r, data = c.req("POST", "/move", _move_form(c, g, ["5", "6"], regla="1", pasados="1"), JSON_HEADERS)
    assert r.status == 202
    _, t = _task(c, data, state["app"])
    assert t["estado"] == "hecho" and t["mensaje"].startswith("2 correos movidos a «Compras».")
    assert "en segundo plano" in t["mensaje"]
    state["app"].backfill.wait(5)
    assert g.messages["30"].labels == ["Compras"]


def test_js_sends_review_and_move_in_background(env):
    c, *_ = env
    _, js = c.req("GET", "/app.js")
    for needed in ("form.review", "form#mover", "/api/tarea?id=", "esperarTarea", "ev.preventDefault()"):
        assert needed in js, needed
    # va antes que la capa «Un momento…», que respeta defaultPrevented
    assert js.index("esperarTarea(") < js.index("tapar(form.dataset.cargando")


def test_task_queue_runs_one_at_a_time_per_account():
    import time
    from roost.web.tareas import TareaError, Tareas
    q, seen, lock = Tareas(), [], threading.Lock()
    running = {"uno": 0, "max": 0}

    def work(n):
        def run():
            with lock:
                running["uno"] += 1
                running["max"] = max(running["max"], running["uno"])
            time.sleep(0.02)
            seen.append(n)
            with lock:
                running["uno"] -= 1
            if n == 2:
                raise TareaError("visible")
            if n == 3:
                raise OSError("interno")
            return f"hecho {n}"
        return run

    tasks = [q.add("uno", work(n), "falló") for n in range(5)]
    q.wait(5)
    assert seen == [0, 1, 2, 3, 4] and running["max"] == 1
    assert [(t.state, t.message) for t in tasks] == [
        ("hecho", "hecho 0"), ("hecho", "hecho 1"), ("error", "visible"), ("error", "falló"), ("hecho", "hecho 4")]
    assert q.get(tasks[0].id) is tasks[0] and q.get("x") is None


# ---------- Cuenta con cambios en marcha: sale cargando hasta que terminan ----------

def test_account_with_task_running_shows_loading_until_done(env):
    c, state, _ = env
    c.login()
    app, gate = state["app"], threading.Event()
    app.tareas.add("uno", lambda: gate.wait(5) and "hecho", "falló")
    _, data = c.req("GET", "/api/estadisticas?period=30d&partes=1")
    j = json.loads(data)
    assert "class='card pendiente'" in j["html"] and "<p>Clasificando…</p>" in j["html"]
    assert j["datos"]["cuentas"][0]["ocupada"] == "Clasificando…" and "<b data-total-general>…</b>" in j["html"]
    _, data = c.req("GET", "/api/cuenta?account=uno&period=30d")
    j = json.loads(data)
    assert j["ocupada"] == "Clasificando…" and "data-pendiente='1'" in j["tile"]
    assert state["opens"] == 0  # con cambios a medias no se lee Gmail
    gate.set()
    app.tareas.wait(5)
    _, data = c.req("GET", "/api/cuenta?account=uno&period=30d")
    j = json.loads(data)
    assert "ocupada" not in j and j["datos"]["total"] == 1 and state["opens"] == 1


def test_account_applying_rule_to_past_emails_shows_it(env):
    from roost.backfill import Backfill
    c, state, _ = env
    c.login()
    app, gate = state["app"], threading.Event()

    class Slow:
        def __enter__(self):
            gate.wait(5)
            raise OSError("sin red")

        def __exit__(self, *a):
            return False

    seen = []
    app.backfill.on_done = lambda job: seen.append((job.state, app.busy("uno")))
    app.backfill.add(Backfill("uno", "a@x.test", "Compras"), Slow)
    _wait_until(lambda: app.busy("uno") == "Aplicando regla…")
    _, data = c.req("GET", "/api/cuenta?account=uno&period=30d")
    assert json.loads(data)["ocupada"] == "Aplicando regla…"
    gate.set()
    app.backfill.wait(5)
    # las cifras se olvidan antes de darla por terminada: quien deja de verla ocupada lee lo nuevo
    assert seen == [("en curso", "Aplicando regla…")] and app.busy("uno") == ""


def test_busy_accounts_ignored_without_parts(env):
    """Sin partes (JSON sin app.js) se lee como siempre."""
    c, state, _ = env
    c.login()
    gate = threading.Event()
    state["app"].tareas.add("uno", lambda: gate.wait(5) and "x", "f")
    _, data = c.req("GET", "/api/estadisticas?period=30d")
    gate.set()
    assert json.loads(data)["datos"]["total"] == 1


def test_js_keeps_asking_while_account_busy(env):
    c, *_ = env
    _, js = c.req("GET", "/app.js")
    assert "j.ocupada" in js and "HASTA_OCUPADA" in js
