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


# ---------- Seguridad por asunto ----------

from roost.classify import normalize_text, security_match  # noqa: E402

RULE_LALIGA = Rule("domain", "fans.ejemplo.test", "Deportes")


@pytest.mark.parametrize("subject", [
    "Información importante sobre un incidente de seguridad que afecta a tus datos personales",
    "Problemas de seguridad en tu cuenta",
    "ALERTA DE SEGURIDAD",
    "Aviso: brecha de seguridad",
    "Hemos detectado una filtración de datos",
    "Actividad sospechosa en tu cuenta",
    "Intento de inicio de sesión sospechoso",
    "Acceso no autorizado detectado",
    "Tu cuenta ha sido comprometida",
    "Security alert: new sign-in",
    "Important notice about a data breach",
    "Suspicious sign-in attempt",
])
def test_security_subjects_match(subject):
    assert security_match(subject) is not None


@pytest.mark.parametrize("subject", [
    "Tu código de seguridad es 123456",
    "Consejos de seguridad para el verano",
    "Cambios en nuestra política de privacidad",
    "Fwd: Llena tu carrito de ofertas",
    "Password reset request",
    "",
])
def test_ordinary_subjects_do_not_match(subject):
    assert security_match(subject) is None


def test_normalize_text_ignores_case_accents_and_punctuation():
    assert normalize_text("¡Incidente de SEGURIDAD!") == "incidente de seguridad"
    assert normalize_text("sign-in") == "sign in"


def test_extra_keywords_are_whole_phrases():
    assert security_match("Aviso de Phishing", ["phishing"]) == "phishing"
    assert security_match("Ofertas phishingless", ["phishing"]) is None


def test_security_wins_over_sender_rules_when_enabled():
    subject = "Incidente de seguridad que afecta a tus datos"
    d = classify([RULE_LALIGA], "no-reply@fans.ejemplo.test", "Por revisar", subject=subject,
                 security_label="Seguridad")
    assert d.label == "Seguridad" and d.rule.source == "security"
    # Desactivada (sin etiqueta), manda la regla de remitente como siempre.
    assert classify([RULE_LALIGA], "no-reply@fans.ejemplo.test", subject=subject).label == "Deportes"
    # Asunto normal: sigue la regla de remitente.
    assert classify([RULE_LALIGA], "no-reply@fans.ejemplo.test", subject="Jornada 17",
                    security_label="Seguridad").label == "Deportes"
