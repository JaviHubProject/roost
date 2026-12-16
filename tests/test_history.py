"""Historial de cambios del panel y deshacerlos (roost/history.py), tareas que sobreviven a un
reinicio (roost/web/tareas.py, roost/backfill.py) y limpieza de datos viejos (roost/db.py)."""

import re
from datetime import datetime, timedelta, timezone

from roost import db as dbm
from roost import history, tools
from roost.backfill import Backfill, BackfillQueue
from roost.tools import Filtro
from roost.web.tareas import INTERRUPTED, Tareas
from tests.fakegmail import FakeGmail, msg
from tests.test_web import PASSWORD, env  # noqa: F401 - fixture del panel con un Gmail falso


def _box():
    return FakeGmail([
        msg(1, "news@tienda.com", labels=("\\Inbox", "Compras")),
        msg(2, "news@tienda.com", labels=("\\Inbox", "\\Starred")),  # destacado: no se toca
        msg(3, "news@tienda.com", labels=("Compras", "Viejo")),
        msg(4, "ana@amiga.com", labels=("\\Inbox",)),
    ])


def _do(tmp_path, g, flt, action, new_label=""):
    """Aplica la acción apuntándola en el historial, como el panel. Devuelve (db, acción)."""
    db = dbm.connect(tmp_path / "roost.db")
    log = []
    tools.run(g, flt, action, new_label, log=log)
    added, removed = tools.history_args(action, flt, new_label)
    aid = history.record(db, "uno", action, tools.history_detail(flt), log, added=added, removed=removed)
    return db, history.get(db, aid)


def test_undo_trash_restores_labels_and_inbox(tmp_path):
    g = _box()
    db, act = _do(tmp_path, g, Filtro(sender="tienda.com"), "trash")
    assert act.count == 2 and sorted(g.trash_box) == ["1", "3"]
    assert history.undo(g, act, history.items(db, act.id)) == 2
    assert not g.trash_box
    assert sorted(g.messages["1"].labels) == ["Compras", "\\Inbox"]  # vuelve a Recibidos con su etiqueta
    assert sorted(g.messages["3"].labels) == ["Compras", "Viejo"]  # no estaba en Recibidos: no vuelve ahí


def test_undo_trash_skips_what_is_gone(tmp_path):
    g = _box()
    db, act = _do(tmp_path, g, Filtro(sender="tienda.com"), "trash")
    del g.trash_box["1"]  # Gmail ya lo borró para siempre
    assert history.undo(g, act, history.items(db, act.id)) == 1 and "3" in g.messages


def test_undo_archive_puts_back_in_inbox(tmp_path):
    g = _box()
    db, act = _do(tmp_path, g, Filtro(sender="tienda.com", label="Compras"), "archive")
    assert "\\Inbox" not in g.messages["1"].labels
    assert history.undo(g, act, history.items(db, act.id)) == 1
    assert "\\Inbox" in g.messages["1"].labels


def test_undo_read_only_marks_those_that_were_unread(tmp_path):
    g = _box()
    g.messages["1"].unread = True  # el 3 ya estaba leído
    db, act = _do(tmp_path, g, Filtro(sender="tienda.com"), "read")
    assert act.count == 1
    history.undo(g, act, history.items(db, act.id))
    assert g.messages["1"].unread and not g.messages["3"].unread


def test_undo_label_only_removes_it_where_it_was_new(tmp_path):
    g = _box()
    g.messages["3"].labels.append("Leer")  # ya la tenía
    db, act = _do(tmp_path, g, Filtro(sender="tienda.com"), "label", "Leer")
    assert act.count == 1
    history.undo(g, act, history.items(db, act.id))
    assert "Leer" not in g.messages["1"].labels and "Leer" in g.messages["3"].labels


def test_undo_unlabel_gives_it_back(tmp_path):
    g = _box()
    db, act = _do(tmp_path, g, Filtro(label="Compras"), "unlabel")
    assert "Compras" not in g.messages["1"].labels
    history.undo(g, act, history.items(db, act.id))
    assert "Compras" in g.messages["1"].labels and "Compras" in g.messages["3"].labels


def test_undo_move_when_gmail_ignores_the_removal(tmp_path):
    g = FakeGmail([msg(1, "a@x.test", labels=("\\Inbox", "Compras"))])
    g.sticky_remove = True  # como Gmail a veces: -X-GM-LABELS desde «Todos» responde OK y no la quita
    db = dbm.connect(tmp_path / "roost.db")
    aid = history.record(db, "uno", "move", "«Por revisar» → «Compras»", [("g1", [])],
                         added="Compras", removed="Por revisar")
    history.undo(g, history.get(db, aid), history.items(db, aid))
    assert g.messages["1"].labels == ["\\Inbox", "Por revisar"]  # se quitó por la carpeta
    assert g.dropped == [("g1", "Compras")]


def test_claim_once_and_window(tmp_path):
    db = dbm.connect(tmp_path / "roost.db")
    aid = history.record(db, "uno", "trash", "", [("g1", ["\\Inbox"])])
    assert history.claim(db, aid) and not history.claim(db, aid)
    history.release(db, aid)
    assert history.get(db, aid).undoable()
    old = history.get(db, aid)
    assert not old.undoable(datetime.now(timezone.utc) + timedelta(days=history.UNDO_DAYS + 1))
    assert history.record(db, "uno", "trash", "", []) is None  # sin correos no se apunta nada


def test_history_detail_hides_subject_text():
    flt = Filtro.from_form({"sender": "a.com", "subject": "nómina de marzo", "extra": "filename:pdf"})
    text = tools.history_detail(flt)
    assert "a.com" in text and "nómina" not in text and "filename" not in text


# ---------- En el panel ----------

def _csrf(body):
    return re.search(r"name='csrf' value='([^']+)'", body).group(1)


def test_panel_records_bulk_action_and_undoes_it(env):  # noqa: F811
    c, state, _ = env
    g = state["gmail"]
    g.messages.clear()
    for m in _box().messages.values():
        g.messages[m.uid] = m
    c.login()
    _, body = c.req("GET", "/tools")
    r, data = c.req("POST", "/tools/run", {"csrf": _csrf(body), "sender": "tienda.com", "subject": "secreto",
                                           "n_uno": "2", "accion": "trash", "confirmo": "1",
                                           "panel_password": PASSWORD}, {"Accept": "application/json"})
    assert r.status == 202
    state["app"].tareas.wait(5)
    r, body = c.req("GET", "/tools/history")
    assert r.status == 200 and "A la Papelera" in body and "tienda.com" in body
    assert "secreto" not in body  # el texto del asunto no se guarda
    assert "Tareas recientes" in body and "hecho" in body
    aid = re.search(r"name='id' value='(\d+)'", body).group(1)
    r, _ = c.req("POST", "/history/undo", {"csrf": _csrf(body), "id": aid})
    assert r.status == 303 and "Deshaciendo" in r.getheader("Location")
    state["app"].tareas.wait(5)
    assert sorted(g.messages) == ["1", "2", "3", "4"] and not g.trash_box
    _, body = c.req("GET", "/tools/history")
    assert "Deshecho" in body and "name='id'" not in body
    r, _ = c.req("POST", "/history/undo", {"csrf": _csrf(body), "id": aid})
    assert "ya+se+ha+deshecho" in r.getheader("Location")


def test_undo_requires_csrf(env):  # noqa: F811
    c, state, _ = env
    c.login()
    r, _ = c.req("POST", "/history/undo", {"csrf": "x", "id": "1"})
    assert r.status == 403


def test_review_goes_to_history(env):  # noqa: F811
    c, state, _ = env
    state["fallback"] = "Por revisar"
    g = state["gmail"]
    g.messages["7"] = msg(7, "z@y.test", labels=("\\Inbox", "Por revisar"))
    g.messages["8"] = msg(8, "q@y.test", labels=("Compras",))
    c.login()
    _, body = c.req("GET", "/tools")
    r, _ = c.req("POST", "/review", {"csrf": _csrf(body), "account": "uno", "uid": "7", "msgid": "g7",
                                     "label": "Compras"})
    assert r.status == 303
    _, body = c.req("GET", "/tools/history")
    assert "Clasificado a mano" in body and "z@y.test" in body
    aid = re.search(r"name='id' value='(\d+)'", body).group(1)
    c.req("POST", "/history/undo", {"csrf": _csrf(body), "id": aid})
    state["app"].tareas.wait(5)
    assert "Por revisar" in g.messages["7"].labels and "Compras" not in g.messages["7"].labels


# ---------- Tras un reinicio ----------

def test_tasks_survive_restart(tmp_path):
    path = tmp_path / "roost.db"
    t = Tareas(db_path=lambda: path)
    done = t.add("uno", lambda: "Hecho bien.", "fallo", what="Algo")
    t.wait(5)
    db = dbm.connect(path)
    db.execute("INSERT INTO tasks (id, account, what, state, created) VALUES ('x', 'uno', 'Papelera', 'en curso', ?)",
               (dbm.utcnow_iso(),))
    db.commit()
    db.close()
    again = Tareas(db_path=lambda: path)  # el panel se reinicia
    assert again.get(done.id).state == "hecho" and again.get(done.id).message == "Hecho bien."
    cut = again.get("x")
    assert cut.state == "error" and cut.message == INTERRUPTED
    assert [x.what for x in again.recent()] == ["Papelera", "Algo"]


def test_backfill_pending_resumes_after_restart(tmp_path):
    path = tmp_path / "roost.db"
    q = BackfillQueue(db_path=lambda: path)
    db = dbm.connect(path)
    db.execute("INSERT INTO backfill_jobs (account, sender, label, remove, state, created) "
               "VALUES ('uno', 'a@x.test', 'Compras', 'Por revisar', 'en curso', ?)", (dbm.utcnow_iso(),))
    db.commit()
    [job] = q.pending()
    g = FakeGmail([msg(1, "a@x.test", labels=("Por revisar",))])
    done = []
    q2 = BackfillQueue(on_done=done.append, db_path=lambda: path)
    q2.add(job, lambda: g)
    q2.wait(5)
    assert g.messages["1"].labels == ["Compras"] and done[0].changes == [("g1", [])]
    assert not BackfillQueue(db_path=lambda: path).pending()
    shown = BackfillQueue(db_path=lambda: path).jobs()  # tras otro reinicio, «Reglas» aún la enseña
    assert [(j.sender, j.state, j.changed) for j in shown] == [("a@x.test", "hecho", 1)]


def test_backfill_goes_to_history(env):  # noqa: F811
    c, state, _ = env
    app = state["app"]
    g = state["gmail"]
    g.messages["9"] = msg(9, "b@x.test", labels=("Por revisar",))
    app.backfill.add(Backfill("uno", "b@x.test", "Compras", "Por revisar"), lambda: g)
    app.backfill.wait(5)
    c.login()
    _, body = c.req("GET", "/tools/history")
    assert "Regla en correos anteriores" in body and "b@x.test" in body


# ---------- Limpieza ----------

def test_purge_drops_old_rows(tmp_path):
    db = dbm.connect(tmp_path / "roost.db")
    now = datetime(2026, 12, 16, tzinfo=timezone.utc)
    old = (now - timedelta(days=400)).isoformat(timespec="seconds")
    recent = (now - timedelta(days=10)).isoformat(timespec="seconds")
    dbm.record(db, "uno", "1", old, "a@x.test", "L", "manual", 1)
    dbm.record(db, "uno", "2", recent, "a@x.test", "L", "manual", 1)
    a_old = history.record(db, "uno", "trash", "", [("g1", [])], now=now - timedelta(days=40))
    a_new = history.record(db, "uno", "trash", "", [("g2", [])], now=now - timedelta(days=5))
    db.execute("INSERT INTO alerts_sent (account, msgid, sent_at) VALUES ('uno', 'v', '2026-01-01 00:00:00')")
    db.execute("INSERT INTO alerts_sent (account, msgid, sent_at) VALUES ('uno', 'n', '2026-12-15 00:00:00')")
    db.commit()
    out = dbm.purge(db, keep_days=365, undo_days=history.UNDO_DAYS, now=now)
    assert out["messages"] == 1 and out["alerts_sent"] == 1
    assert [r[0] for r in db.execute("SELECT msgid FROM messages")] == ["2"]
    assert history.get(db, a_old) is not None and history.items(db, a_old) == []  # ya no se puede deshacer
    assert history.items(db, a_new) == [("g2", [])]
