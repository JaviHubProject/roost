import pytest

from roost.classify import Rule, classify, matches, parse_sender, validate_rule


@pytest.mark.parametrize("header,expected", [
    ("Tienda <Avisos@Tienda.example>", "avisos@tienda.example"),
    ("avisos@tienda.example", "avisos@tienda.example"),
    ('"Apellido, Nombre" <nombre@example.org>', "nombre@example.org"),
    ("=?utf-8?q?Jos=C3=A9?= <jose@example.org>", "jose@example.org"),
    ("", ""),
    (None, ""),
    ("Sin dirección", ""),
])
def test_parse_sender(header, expected):
    assert parse_sender(header) == expected


def test_address_rule_is_exact():
    r = Rule("address", "a@example.com", "X")
    assert matches(r, "a@example.com")
    assert not matches(r, "aa@example.com")
    assert not matches(r, "a@example.com.evil.test")


def test_address_rule_case_insensitive_value():
    assert matches(Rule("address", "A@Example.com", "X"), "a@example.com")


def test_domain_rule_matches_subdomains_but_not_lookalikes():
    r = Rule("domain", "example.com", "X")
    assert matches(r, "x@example.com")
    assert matches(r, "x@mail.example.com")
    assert not matches(r, "x@notexample.com")
    assert not matches(r, "x@example.com.evil.test")


def test_regex_rule_case_insensitive():
    r = Rule("regex", r"^no-?reply@", "X")
    assert matches(r, "noreply@a.test")
    assert matches(r, "no-reply@a.test")
    assert not matches(r, "reply@a.test")


def test_first_matching_rule_wins():
    rules = [
        Rule("address", "jefe@empresa.test", "Importante"),
        Rule("domain", "empresa.test", "Trabajo"),
    ]
    assert classify(rules, "jefe@empresa.test").label == "Importante"
    assert classify(rules, "otro@empresa.test").label == "Trabajo"


def test_fallback_label():
    assert classify([], "x@y.test", "Sin clasificar").label == "Sin clasificar"
    d = classify([], "x@y.test", "")
    assert d.label is None and d.rule is None


def test_empty_sender_never_matches():
    rules = [Rule("regex", ".*", "Todo")]
    assert classify(rules, "", "F").label == "F"


@pytest.mark.parametrize("rule", [
    Rule("otro", "a@b.c", "X"),
    Rule("address", "sin-arroba", "X"),
    Rule("domain", "a@b.c", "X"),
    Rule("domain", "localhost", "X"),
    Rule("regex", "(", "X"),
    Rule("address", "a@b.c", ""),
    Rule("address", "a@b.c", "[Gmail]/Spam"),
    Rule("address", "a@b.c", "INBOX"),
    Rule("address", "a@b.c", "/Mal"),
    Rule("address", "a@b.c", "A//B"),
    Rule("address", "a@b.c", 'Con"comillas'),
])
def test_invalid_rules(rule):
    with pytest.raises(ValueError):
        validate_rule(rule)


def test_valid_rule_with_nested_unicode_label():
    validate_rule(Rule("domain", "example.com", "Hogar/Calefacción"))
