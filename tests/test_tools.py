"""Herramientas: filtros, acciones en masa y análisis (roost/tools.py) y sus páginas del panel."""

import json
import re

import pytest

from roost import tools
from roost.tools import Filtro, ToolError
from tests.fakegmail import FakeGmail, msg
from tests.test_web import PASSWORD, env  # noqa: F401 - fixture del panel con un Gmail falso


# ---------- Filtro ----------

def test_filter_builds_gmail_query():
    f = Filtro.from_form({"sender": "News@Tienda.com", "after": "2025-01-01", "before": "2025-01-31",
                          "subject": 'oferta "gratis"\\', "state": "unread", "attachment": "1", "min_mb": "5",
                          "category": "promotions", "age": "1y", "where": "inbox", "extra": "-from:jefe"})
    raw = f.raw()
    assert raw.startswith("from:news@tienda.com after:2025/01/01 before:2025/02/01 subject:(oferta gratis)")
    for term in ("is:unread", "has:attachment", "larger:5M", "category:promotions", "older_than:1y", "in:inbox",
                 "(-from:jefe)"):
        assert term in raw
    assert raw.endswith("-is:starred")  # los destacados no se tocan nunca
    assert '"' not in raw and "\\" not in raw  # va dentro de la cadena entre comillas de X-GM-RAW


def test_filter_label_goes_in_query_only_when_asked():
    f = Filtro.from_form({"label": "Mis Cosas/Viejas", "sender": "a.com"})
    assert "label:" not in f.raw()
    assert f.raw(with_label=True).startswith("label:mis-cosas-viejas ")


@pytest.mark.parametrize("form", [
    {"sender": "a b@c.com"}, {"sender": "x;rm"}, {"after": "2025-13-01"}, {"after": "2025-02-01", "before": "2025-01-01"},
    {"min_mb": "0"}, {"min_mb": "abc"}, {"category": "spam"}, {"label": '"raro"'}, {"label": "[Gmail]/Papelera"},
    {"state": "x"},
])
def test_filter_rejects_bad_values(form):
    with pytest.raises(ToolError):
        Filtro.from_form(form)


def test_filter_roundtrip_and_empty():
    f = Filtro.from_form({"sender": "a.com", "attachment": "1"})
    assert Filtro.from_form(f.to_form()) == f
    assert Filtro.from_form({}).empty()


def test_check_refuses_dangerous_or_incomplete_actions():
    empty = Filtro()
    with pytest.raises(ToolError, match="al menos un filtro"):
        tools.check(empty, "trash")
    f = Filtro(sender="a.com")
    for action, label in (("borrar", ""), ("unlabel", ""), ("label", ""), ("label", "[Gmail]/Spam")):
        with pytest.raises(ToolError):
            tools.check(f, action, label)
    tools.check(f, "trash")


# ---------- Acciones ----------

def _box():
    return FakeGmail([
        msg(1, "news@tienda.com", labels=("\\Inbox", "Compras")),
        msg(2, "news@tienda.com", labels=("\\Inbox", "\\Starred")),  # destacado: no se toca
        msg(3, "news@tienda.com", labels=("Compras",)),
        msg(4, "ana@amiga.com", labels=("\\Inbox",)),
    ])


def test_trash_skips_starred_and_others():
    g = _box()
    n = tools.run(g, Filtro(sender="tienda.com"), "trash", seen=2)
    assert n == 2 and sorted(g.trashed) == ["1", "3"]
    assert g.selected == "ALL" and g.readonly is False
    assert set(g.messages) == {"2", "4"}


def test_trash_inside_label_folder():
    g = _box()
    assert tools.run(g, Filtro(label="Compras"), "trash") == 2
    assert g.selected == "Compras" and sorted(g.trashed) == ["1", "3"]


def test_run_stops_if_many_more_than_preview():
    g = FakeGmail([msg(i, "x@lista.com") for i in range(1, 60)])
    with pytest.raises(ToolError, match="Repite la vista previa"):
        tools.run(g, Filtro(sender="lista.com"), "trash", seen=10)
    assert not g.trashed
    assert tools.run(g, Filtro(sender="lista.com"), "trash", seen=50) == 59  # unos pocos nuevos: sigue


def test_archive_expunges_from_inbox_only():
    g = _box()
    n = tools.run(g, Filtro(sender="tienda.com", label="Compras"), "archive")
    assert n == 1 and g.expunged == [("INBOX", "1")]
    assert g.raw_queries[-1].startswith('"label:compras from:tienda.com')
    assert g.messages["1"].labels == ["Compras"]


def test_archive_and_unlabel_need_all_mail_visible():
    g = _box()
    del g.special["\\All"]
    for action, f in (("archive", Filtro(sender="tienda.com")), ("unlabel", Filtro(label="Compras"))):
        with pytest.raises(ToolError, match="Todos"):
            tools.run(g, f, action)
    assert not g.expunged


def test_unlabel_read_and_label():
    g = _box()
    assert tools.run(g, Filtro(label="Compras"), "unlabel") == 2
    assert g.expunged == [("Compras", "1"), ("Compras", "3")] and "Compras" not in g.messages["3"].labels
    g = _box()
    g.messages["4"].unread = True
    assert tools.run(g, Filtro(sender="amiga.com"), "read") == 1 and not g.messages["4"].unread
    assert tools.run(g, Filtro(sender="amiga.com"), "label", "Amigos") == 1
    assert ("4", "Amigos") in g.stored


def test_missing_label_in_an_account_is_zero():
    g = _box()
    g.select = lambda mailbox, readonly=True: False
    assert tools.run(g, Filtro(label="NoExiste"), "trash") == 0


# ---------- Análisis ----------

def test_unsubscribe_link_only_https_or_mailto():
    assert tools.unsubscribe_link("<mailto:baja@x.com>, <https://x.com/baja?id=1>") == "https://x.com/baja?id=1"
    assert tools.unsubscribe_link("<mailto:baja@x.com>") == "mailto:baja@x.com"
    for bad in ("<javascript:alert(1)>", "<http://x.com/baja>", "https://sin-angulos.com", "<data:text/html,hola>"):
        assert tools.unsubscribe_link(bad) == ""


def test_top_senders_and_newsletters():
    msgs = [msg(1, "a@x.com"), msg(2, "a@x.com"), msg(3, "b@y.com")]
    msgs[0].size, msgs[1].size, msgs[2].size = 1000, 3000, 50
    msgs[1].unread = True
    msgs[2].unsubscribe = "<https://y.com/baja>"
    g = FakeGmail(msgs)
    total, read, rows = tools.top_senders(g, 30)
    assert (total, read) == (3, 3)
    assert [(r.sender, r.count, r.size, r.unread) for r in rows] == [("a@x.com", 2, 4000, 1), ("b@y.com", 1, 50, 0)]
    _, _, news = tools.newsletters(g, 30)
    assert [(r.sender, r.unsubscribe) for r in news] == [("b@y.com", "https://y.com/baja")]


def test_heavy_sorted_by_size():
    msgs = [msg(1, "a@x.com"), msg(2, "b@x.com"), msg(3, "c@x.com")]
    msgs[0].size, msgs[1].size, msgs[2].size = 6 << 20, 30 << 20, 1 << 20
    total, _, rows = tools.heavy(FakeGmail(msgs), 5)
    assert total == 2 and [m.uid for m in rows] == ["2", "1"]


# ---------- Panel ----------

JSON_HEADERS = {"Accept": "application/json"}


def _csrf(body):
    return re.search(r"name='csrf' value='([^']+)'", body).group(1)


def test_tools_in_nav_and_form(env):  # noqa: F811
    c, *_ = env
    c.login()
    r, body = c.req("GET", "/tools?sender=tienda.com")
    assert r.status == 200 and "href='/tools' aria-current=page>Herramientas" in body
    assert "value='tienda.com'" in body and "action='/tools/preview'" in body


def test_preview_and_run_in_background(env):  # noqa: F811
    c, state, _ = env
    g = state["gmail"]
    g.messages.clear()
    for m in _box().messages.values():
        g.messages[m.uid] = m
    g.messages["3"].subject = "<script>alert(1)</script>"
    c.login()
    r, body = c.view("/tools/preview?sender=tienda.com")
    assert r.status == 200 and c.last_json["datos"]["total"] == 2
    assert "&lt;script&gt;" in body and "<script>alert(1)" not in body
    assert "name='n_uno' value='2'" in body and "name='action'" not in body  # taparía form.action en JS and "Confirmo que se aplique a 2 correos" in body
    csrf = _csrf(body)
    form = {"csrf": csrf, "account": "", "sender": "tienda.com", "n_uno": "2", "accion": "trash"}
    r, data = c.req("POST", "/tools/run", form, JSON_HEADERS)
    assert r.status == 400 and "confirmación" in json.loads(data)["error"] and not g.trashed
    r, data = c.req("POST", "/tools/run", {**form, "confirmo": "1", "panel_password": "mala"}, JSON_HEADERS)
    assert r.status == 400 and "incorrecta" in json.loads(data)["error"] and not g.trashed
    r, data = c.req("POST", "/tools/run", {**form, "confirmo": "1", "panel_password": PASSWORD}, JSON_HEADERS)
    assert r.status == 202
    [task] = json.loads(data)["tareas"]
    state["app"].tareas.wait(5)
    r, data = c.req("GET", "/api/tarea?id=" + task["tarea"])
    j = json.loads(data)
    assert j["estado"] == "hecho" and "2 correos a la Papelera" in j["mensaje"]
    assert sorted(g.trashed) == ["1", "3"] and "2" in g.messages


def test_run_without_javascript_redirects_without_password(env):  # noqa: F811
    c, state, _ = env
    c.login()
    _, body = c.req("GET", "/tools")
    r, _ = c.req("POST", "/tools/run", {"csrf": _csrf(body), "sender": "x.test", "n_uno": "1", "accion": "read",
                                        "confirmo": "1", "panel_password": PASSWORD})
    loc = r.getheader("Location")
    assert r.status == 303 and loc.startswith("/tools?") and "sender=x.test" in loc and "panel_password" not in loc
    state["app"].tareas.wait(5)


def test_run_requires_csrf_and_filter(env):  # noqa: F811
    c, state, _ = env
    c.login()
    _, body = c.req("GET", "/tools")
    r, _ = c.req("POST", "/tools/run", {"csrf": "x", "sender": "a.com", "confirmo": "1", "n_uno": "1",
                                        "accion": "trash"}, JSON_HEADERS)
    assert r.status == 403
    r, data = c.req("POST", "/tools/run", {"csrf": _csrf(body), "confirmo": "1", "n_uno": "1", "accion": "trash",
                                           "panel_password": PASSWORD}, JSON_HEADERS)
    assert r.status == 400 and "al menos un filtro" in json.loads(data)["error"]
    assert not state["gmail"].trashed


def test_empty_filter_preview_refused(env):  # noqa: F811
    c, *_ = env
    c.login()
    _, body = c.view("/tools/preview?account=uno")
    assert "al menos un filtro" in body


def test_analysis_pages_escape(env):  # noqa: F811
    c, state, _ = env
    g = state["gmail"]
    m = g.messages["1"]
    m.sender_display = "<b>malo</b> <a@x.test>"
    m.unsubscribe = "<javascript:alert(1)>, <https://x.test/baja?a=1&b=2>"
    m.size = 30 << 20
    c.login()
    for path in ("/tools/senders", "/tools/unsubscribe?dias=90", "/tools/heavy?mb=25"):
        r, body = c.view(path)
        assert r.status == 200 and "<b>malo</b>" not in body, path
    _, body = c.view("/tools/unsubscribe")
    assert "href='https://x.test/baja?a=1&amp;b=2'" in body and "javascript:" not in body
