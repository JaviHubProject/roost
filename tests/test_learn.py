from roost.classify import Rule
from roost.learn import learn_rules


def obs(*pairs):
    return list(pairs)


def test_sender_in_single_label_creates_rule():
    r = learn_rules(obs(("Compras", "a@shop.test"), ("Compras", "a@shop.test")))
    assert r.rules == [Rule("address", "a@shop.test", "Compras", "learned")]


def test_sender_in_several_labels_creates_no_rule():
    r = learn_rules(obs(
        ("Compras", "a@shop.test"), ("Compras", "a@shop.test"),
        ("Facturas", "a@shop.test"),
    ))
    assert r.rules == []
    assert r.ambiguous == {"a@shop.test": {"Compras": 2, "Facturas": 1}}


def test_parent_and_child_labels_count_as_different():
    r = learn_rules(obs(("Finanzas", "b@bank.test"), ("Finanzas/Banco", "b@bank.test")))
    assert r.rules == []
    assert "b@bank.test" in r.ambiguous


def test_message_with_two_labels_is_ambiguous():
    # Un mismo correo con dos etiquetas aporta dos observaciones.
    r = learn_rules(obs(("A", "x@y.test"), ("B", "x@y.test"), ("A", "x@y.test"), ("B", "x@y.test")))
    assert r.rules == [] and "x@y.test" in r.ambiguous


def test_min_messages():
    r = learn_rules(obs(("A", "uno@y.test"), ("A", "dos@y.test"), ("A", "dos@y.test")), min_messages=2)
    assert [x.value for x in r.rules] == ["dos@y.test"]
    assert r.too_few == {"uno@y.test": ("A", 1)}


def test_sender_normalized_to_lowercase():
    r = learn_rules(obs(("A", "X@Y.test"), ("A", "x@y.test")))
    assert [x.value for x in r.rules] == ["x@y.test"]


def test_system_ignored_and_invalid_labels_are_skipped():
    r = learn_rules(obs(
        ("INBOX", "a@y.test"), ("INBOX", "a@y.test"),
        ("[Gmail]/Enviados", "a@y.test"), ("[Gmail]/Enviados", "a@y.test"),
        ("Pendiente", "a@y.test"), ("Pendiente", "a@y.test"),
        ("Compras", "a@y.test"), ("Compras", "a@y.test"),
    ), ignore_labels=["Pendiente"])
    # Solo cuenta "Compras": no es ambiguo por estar también en INBOX o en una ignorada.
    assert r.rules == [Rule("address", "a@y.test", "Compras", "learned")]


def test_invalid_senders_skipped():
    r = learn_rules(obs(("A", ""), ("A", "sin-arroba"), ("A", None)), min_messages=1)
    assert r.rules == [] and not r.ambiguous


def test_manual_rule_with_same_label_makes_learned_redundant():
    manual = [Rule("domain", "y.test", "A")]
    r = learn_rules(obs(("A", "x@y.test"), ("A", "x@y.test")), manual_rules=manual)
    assert r.rules == [] and r.redundant == ["x@y.test"]


def test_manual_rule_with_other_label_is_reported_as_conflict():
    manual = [Rule("domain", "y.test", "B")]
    r = learn_rules(obs(("A", "x@y.test"), ("A", "x@y.test")), manual_rules=manual)
    assert r.rules == [] and r.conflicts == {"x@y.test": ("A", "B")}


def test_output_is_deterministic_and_sorted():
    data = obs(("Zeta", "b@t.test"), ("Zeta", "b@t.test"),
               ("alfa", "c@t.test"), ("alfa", "c@t.test"),
               ("alfa", "a@t.test"), ("alfa", "a@t.test"))
    r1 = learn_rules(data)
    r2 = learn_rules(list(reversed(data)))
    assert r1.rules == r2.rules
    assert [(x.label, x.value) for x in r1.rules] == [
        ("alfa", "a@t.test"), ("alfa", "c@t.test"), ("Zeta", "b@t.test")]


def test_learned_rules_classify_like_the_training_data():
    from roost.classify import classify
    data = obs(("Viajes", "res@air.test"), ("Viajes", "res@air.test"),
               ("Banco", "info@bank.test"), ("Banco", "info@bank.test"))
    r = learn_rules(data)
    assert classify(r.rules, "res@air.test").label == "Viajes"
    assert classify(r.rules, "info@bank.test").label == "Banco"
    assert classify(r.rules, "otro@bank.test").label is None
