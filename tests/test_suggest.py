"""Reglas sugeridas a partir de lo clasificado a mano (roost/suggest.py) y su formulario en el panel."""

import re

from roost import db as dbm
from roost.config import parse_settings
from roost.suggest import suggestions
from tests.fakegmail import msg
from tests.test_web import env  # noqa: F401 - fixture del panel con un Gmail falso


def _rows(db, *rows):
    for i, (sender, label, source) in enumerate(rows):
        dbm.record(db, "uno", f"m{i}", "2026-12-14T08:00:00+00:00", sender, label, source, 1)
    db.commit()


def test_suggests_senders_always_sent_to_one_label(tmp_path):
    s = parse_settings({"account": [{"id": "uno", "email": "u@x.test"}], "general": {"fallback_label": "Por revisar"}},
                       tmp_path)
    s.rules_dir.mkdir(parents=True)
    (s.rules_dir / "uno.toml").write_text('[[rule]]\nmatch = "address"\nvalue = "ya@x.test"\nlabel = "Otra"\n',
                                          encoding="utf-8")
    db = dbm.connect(s.db_path)
    _rows(db,
          ("a@x.test", "Compras", "panel"), ("A@x.test", "Compras", "panel"), ("a@x.test", "Compras", "panel"),
          ("b@x.test", "Compras", "panel"), ("b@x.test", "Viajes", "panel"),  # ambiguo
          ("c@x.test", "Viajes", "panel"),  # solo una vez
          ("ya@x.test", "Compras", "panel"), ("ya@x.test", "Compras", "panel"),  # ya tiene regla manual
          ("d@x.test", "Compras", "manual"), ("d@x.test", "Compras", "manual"))  # clasificados por una regla
    assert [(x.sender, x.label, x.times) for x in suggestions(db, s, "uno")] == [("a@x.test", "Compras", 3)]


def _csrf(body):
    return re.search(r"name='csrf' value='([^']+)'", body).group(1)


def _seed(state):
    s = state["app"].load_settings()
    db = dbm.connect(s.db_path)
    for i in range(2):
        dbm.record(db, "uno", f"p{i}", "2026-12-14T08:00:00+00:00", "tienda@x.test", "Compras", "panel", 1)
    db.commit()
    db.close()
    return s


def test_review_page_shows_suggestion_and_creates_rule(env):  # noqa: F811
    c, state, _ = env
    state["fallback"] = "Por revisar"
    g = state["gmail"]
    g.messages["7"] = msg(7, "tienda@x.test", labels=("\\Inbox", "Por revisar"))
    g.messages["8"] = msg(8, "otro@x.test", labels=("Compras",))
    s = _seed(state)
    c.login()
    _, body = c.view("/label?account=uno&label=Por+revisar&period=all")
    assert "Reglas sugeridas" in body and "tienda@x.test" in body and "action='/rules/suggest'" in body
    r, _ = c.req("POST", "/rules/suggest", {"csrf": _csrf(body), "account": "uno", "sender": "tienda@x.test",
                                            "label": "Compras", "volver": "review", "period": "all", "pasados": "1"})
    loc = r.getheader("Location")
    assert r.status == 303 and loc.startswith("/label?") and "Regla+creada" in loc and "pasados=1" in loc
    state["app"].backfill.wait(5)
    assert 'value = "tienda@x.test"' in (s.rules_dir / "uno.toml").read_text(encoding="utf-8")
    assert g.messages["7"].labels == ["\\Inbox", "Compras"]  # la regla se aplicó al que quedaba
    _, body = c.view(loc)
    assert "Regla creada" in body and "Reglas sugeridas" not in body  # ya tiene regla: no se sugiere más


def test_rules_page_lists_suggestions(env):  # noqa: F811
    c, state, _ = env
    state["fallback"] = "Por revisar"
    _seed(state)
    c.login()
    _, body = c.req("GET", "/rules")
    assert "Reglas sugeridas" in body and "2 veces a mano" in body
    r, _ = c.req("POST", "/rules/suggest", {"csrf": _csrf(body), "account": "uno", "sender": "tienda@x.test",
                                            "label": "Compras"})
    assert r.getheader("Location").startswith("/rules?ok=")
    r, _ = c.req("POST", "/rules/suggest", {"csrf": _csrf(body), "account": "uno", "sender": "tienda@x.test",
                                            "label": "Compras"})
    assert "ya+ten" in r.getheader("Location")


def test_suggest_rejects_bad_input(env):  # noqa: F811
    c, state, _ = env
    state["fallback"] = "Por revisar"
    c.login()
    _, body = c.req("GET", "/rules")
    for form in ({"account": "nadie", "sender": "a@x.test", "label": "L"},
                 {"account": "uno", "sender": "sin arroba", "label": "L"},
                 {"account": "uno", "sender": "a@x.test", "label": "Por revisar"},
                 {"account": "uno", "sender": "a@x.test", "label": "[Gmail]/Papelera"}):
        r, _ = c.req("POST", "/rules/suggest", {"csrf": _csrf(body), **form})
        assert "aviso=Regla+no+v" in r.getheader("Location"), form
    r, _ = c.req("POST", "/rules/suggest", {"csrf": "x", "account": "uno", "sender": "a@x.test", "label": "L"})
    assert r.status == 403
