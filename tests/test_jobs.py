from datetime import datetime, timezone

import pytest

from roost import db as dbm
from roost.config import Account, load_rules, parse_settings, write_learned_rules
from roost.jobs import (classify_account, digest_due, digest_text, learn_account, run_alerts,
                        run_digest, to_utc_iso)
from tests.fakegmail import FakeGmail, msg

ACC = Account(id="prueba", email="yo@example.test")


def settings(tmp_path, **sections):
    raw = {"account": [{"id": ACC.id, "email": ACC.email}]}
    raw.update(sections)
    s = parse_settings(raw, tmp_path)
    s.rules_dir.mkdir(parents=True, exist_ok=True)
    return s


def write_rules(s, text):
    (s.rules_dir / f"{ACC.id}.toml").write_text(text)


@pytest.fixture
def db(tmp_path):
    d = dbm.connect(tmp_path / "data" / "roost.db")
    yield d
    d.close()


RULES = '''
[[rule]]
match = "domain"
value = "tienda.test"
label = "Compras"
'''


def test_classify_simulate_does_not_touch_gmail(tmp_path, db):
    s = settings(tmp_path)
    write_rules(s, RULES)
    g = FakeGmail([msg(1, "a@tienda.test"), msg(2, "x@otro.test")])
    rep = classify_account(s, ACC, db, lambda a: g, apply=False)
    assert g.readonly is True and g.stored == []
    assert rep.by_label == {"Compras": 1} and rep.no_rule == 1
    assert db.execute("SELECT label, applied FROM messages").fetchall() == [("Compras", 0)]


def test_classify_apply_labels_and_records(tmp_path, db):
    s = settings(tmp_path, general={"fallback_label": "Sin clasificar"})
    write_rules(s, RULES)
    g = FakeGmail([msg(1, "a@tienda.test"), msg(2, "x@otro.test")])
    rep = classify_account(s, ACC, db, lambda a: g, apply=True)
    assert sorted(g.stored) == [("1", "Compras"), ("2", "Sin clasificar")]
    assert rep.by_label == {"Compras": 1, "Sin clasificar": 1}
    rows = db.execute("SELECT msgid, label, rule_source, applied FROM messages ORDER BY msgid").fetchall()
    assert rows == [("g1", "Compras", "manual", 1), ("g2", "Sin clasificar", "fallback", 1)]


def test_classify_skips_already_labeled_and_is_idempotent(tmp_path, db):
    s = settings(tmp_path)
    write_rules(s, RULES)
    g = FakeGmail([msg(1, "a@tienda.test", labels=("\\Inbox", "Mía")), msg(2, "b@tienda.test")])
    rep = classify_account(s, ACC, db, lambda a: g, apply=True)
    assert rep.already_labeled == 1 and g.stored == [("2", "Compras")]
    rep2 = classify_account(s, ACC, db, lambda a: g, apply=True)
    assert rep2.already_labeled == 2 and g.stored == [("2", "Compras")]


def test_simulated_then_applied_updates_record(tmp_path, db):
    s = settings(tmp_path)
    write_rules(s, RULES)
    g = FakeGmail([msg(1, "a@tienda.test")])
    classify_account(s, ACC, db, lambda a: g, apply=False)
    classify_account(s, ACC, db, lambda a: g, apply=True)
    assert db.execute("SELECT applied FROM messages").fetchall() == [(1,)]


def test_learn_end_to_end_then_classify(tmp_path, db):
    s = settings(tmp_path, learning={"min_messages": 2})
    labeled = [
        msg(1, "res@viajes.test", labels=("Viajes",)),
        msg(2, "res@viajes.test", labels=("Viajes",)),
        msg(3, "mixto@x.test", labels=("Viajes",)),
        msg(4, "mixto@x.test", labels=("Trabajo",)),
        msg(5, "solo@uno.test", labels=("Trabajo",)),
    ]
    result, per_label = learn_account(s, ACC, lambda a: FakeGmail(labeled))
    assert [(r.value, r.label) for r in result.rules] == [("res@viajes.test", "Viajes")]
    assert "mixto@x.test" in result.ambiguous
    assert per_label == {"Trabajo": 2, "Viajes": 3}

    write_learned_rules(s, ACC.id, result.rules)
    assert [r.source for r in load_rules(s, ACC.id)] == ["learned"]
    g = FakeGmail([msg(10, "res@viajes.test"), msg(11, "mixto@x.test")])
    rep = classify_account(s, ACC, db, lambda a: g, apply=True)
    assert g.stored == [("10", "Viajes")] and rep.no_rule == 1


def test_learn_ignores_fallback_label(tmp_path):
    s = settings(tmp_path, general={"fallback_label": "Sin clasificar"})
    labeled = [msg(1, "a@b.test", labels=("Sin clasificar",)), msg(2, "a@b.test", labels=("Sin clasificar",))]
    result, _ = learn_account(s, ACC, lambda a: FakeGmail(labeled))
    assert result.rules == []


def test_fallback_label_is_never_learned(tmp_path):
    # Aunque no esté en ignore_labels y tenga muchos correos de un único remitente.
    s = settings(tmp_path, general={"fallback_label": "Por revisar"},
                 learning={"min_messages": 1, "ignore_labels": []})
    labeled = [msg(i, "solo@fallback.test", labels=("Por revisar",)) for i in range(1, 11)]
    labeled += [
        # Un remitente en fallback y en una etiqueta real: se aprende la real, no es ambiguo.
        msg(20, "tienda@x.test", labels=("Por revisar",)),
        msg(21, "tienda@x.test", labels=("Compras",)),
    ]
    result, per_label = learn_account(s, ACC, lambda a: FakeGmail(labeled))
    assert "Por revisar" not in per_label
    assert all(r.label != "Por revisar" for r in result.rules)
    assert [(r.value, r.label) for r in result.rules] == [("tienda@x.test", "Compras")]
    assert not result.ambiguous and not result.too_few


def test_example_config_ignores_fallback_label():
    import tomllib
    from pathlib import Path
    raw = tomllib.loads((Path(__file__).parent.parent / "examples" / "roost.example.toml").read_text())
    fb = raw["general"]["fallback_label"]
    assert fb and fb in raw["learning"]["ignore_labels"]


def test_alerts_seed_then_notify(tmp_path, db):
    s = settings(tmp_path, alerts={"enabled": True, "labels": ["Importante"], "starred_replies": True})
    sent = []
    send = lambda t, b: sent.append((t, b))
    g = FakeGmail([msg(1, "a@x.test", labels=("\\Inbox", "Importante"))])
    assert run_alerts(s, None, db, lambda a: g, send=send) == 0  # primera vez: siembra
    g.messages["2"] = msg(2, "b@x.test", labels=("\\Inbox", "Importante"))
    g.messages["3"] = msg(3, "c@x.test", labels=("\\Inbox",))
    g.messages["4"] = msg(4, "d@x.test", labels=("\\Inbox",), thrid="T")
    g.messages["5"] = msg(5, "yo@example.test", labels=("\\Inbox",), thrid="T")  # respuesta propia
    g.starred_threads = {"T"}
    assert run_alerts(s, None, db, lambda a: g, send=send) == 2
    assert sent == [("prueba: Etiqueta Importante", "De: b@x.test"),
                    ("prueba: Respuesta a un hilo destacado", "De: d@x.test")]
    assert run_alerts(s, None, db, lambda a: g, send=send) == 0  # no repite


def test_alert_send_failure_retries_later(tmp_path, db):
    s = settings(tmp_path, alerts={"enabled": True, "labels": ["Importante"]})
    dbm.set_meta(db, f"alerts.seeded.{ACC.id}", "1")
    g = FakeGmail([msg(1, "a@x.test", labels=("\\Inbox", "Importante"))])

    def boom(t, b):
        raise OSError("sin red")
    assert run_alerts(s, None, db, lambda a: g, send=boom) == 0
    assert run_alerts(s, None, db, lambda a: g, send=lambda t, b: None) == 1


def test_digest(tmp_path, db):
    s = settings(tmp_path, general={"timezone": "Europe/Madrid"}, digest={"time": "08:00"})
    now = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)
    dbm.record(db, "prueba", "1", "2026-12-14T08:00:00+00:00", "a@b.test", "Compras", "manual", 1)
    dbm.record(db, "prueba", "2", "2026-12-14T07:00:00+00:00", "c@b.test", "Compras", "manual", 1)
    dbm.record(db, "prueba", "3", "2026-12-10T07:00:00+00:00", "c@b.test", "Viejo", "manual", 1)
    text = digest_text(s, db, now)
    assert "prueba (2)" in text and "Compras: 2" in text and "Viejo" not in text
    assert digest_due(s, db, datetime(2026, 12, 14, 6, 59, tzinfo=timezone.utc)) is False  # 07:59 local
    assert digest_due(s, db, now) is True
    out = []
    run_digest(s, None, db, now, send=lambda t, b: out.append(b))
    assert out and digest_due(s, db, now) is False


def test_to_utc_iso():
    assert to_utc_iso("Mon, 14 Dec 2026 10:00:00 +0100") == "2026-12-14T09:00:00+00:00"
    assert to_utc_iso("basura").endswith("+00:00")


def test_alerts_failing_account_does_not_stop_the_others(tmp_path, db, caplog):
    raw = {"account": [{"id": "rota", "email": "rota@example.test"}, {"id": "buena", "email": "yo@example.test"}],
           "alerts": {"enabled": True, "labels": ["Importante"]}}
    s = parse_settings(raw, tmp_path)
    g = FakeGmail([msg(1, "a@x.test", labels=("\\Inbox", "Importante"))])

    def opener(account):
        if account.id == "rota":
            raise OSError("Falta la contraseña de aplicación")
        return g

    sent = []
    send = lambda t, b: sent.append(t)
    assert run_alerts(s, None, db, opener, send=send) == 0  # siembra "buena" aunque "rota" falle
    g.messages["2"] = msg(2, "b@x.test", labels=("\\Inbox", "Importante"))
    with caplog.at_level("ERROR"):
        assert run_alerts(s, None, db, opener, send=send) == 1
    assert sent == ["buena: Etiqueta Importante"]
    assert "rota: error en alertas" in caplog.text
    assert dbm.get_meta(db, "alerts.seeded.rota") is None  # la cuenta rota no queda sembrada


def test_classify_sends_security_subjects_to_security_label(tmp_path, db):
    s = settings(tmp_path, general={"fallback_label": "Por revisar"}, security={"label": "Seguridad"})
    write_rules(s, RULES)
    g = FakeGmail([msg(1, "a@tienda.test", subject="Incidente de seguridad en tu pedido"),
                   msg(2, "x@otro.test", subject="Actividad sospechosa en tu cuenta"),
                   msg(3, "a@tienda.test", subject="Tu pedido ha salido")])
    rep = classify_account(s, ACC, db, lambda a: g, apply=True)
    assert sorted(g.stored) == [("1", "Seguridad"), ("2", "Seguridad"), ("3", "Compras")]
    assert rep.by_label == {"Seguridad": 2, "Compras": 1}
    assert db.execute("SELECT DISTINCT rule_source FROM messages WHERE label='Seguridad'").fetchall() == [("security",)]


def test_security_is_off_by_default(tmp_path, db):
    s = settings(tmp_path)
    write_rules(s, RULES)
    g = FakeGmail([msg(1, "a@tienda.test", subject="Incidente de seguridad")])
    classify_account(s, ACC, db, lambda a: g, apply=True)
    assert g.stored == [("1", "Compras")]
