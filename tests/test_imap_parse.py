import pytest

from roost.imap import parse_fetch, parse_gm_labels, parse_list_line, quote_mailbox, utf7_decode, utf7_encode


@pytest.mark.parametrize("text", ["Compras", "Hogar/Calefacción", "A & B", "Été/日本", "Señal ñ"])
def test_utf7_roundtrip(text):
    assert utf7_decode(utf7_encode(text)) == text


def test_utf7_known_values():
    assert utf7_encode("Calefacción") == "Calefacci&APM-n"
    assert utf7_encode("A&B") == "A&-B"


def test_quote_mailbox():
    assert quote_mailbox("Hogar/Calefacción") == '"Hogar/Calefacci&APM-n"'


def test_parse_list_line():
    assert parse_list_line(b'(\\HasNoChildren) "/" "Hogar/Calefacci&APM-n"') == (["\\HasNoChildren"], "Hogar/Calefacción")
    flags, name = parse_list_line(b'(\\HasNoChildren \\Flagged) "/" "[Gmail]/Starred"')
    assert "\\Flagged" in flags and name == "[Gmail]/Starred"
    assert parse_list_line(b'(\\HasNoChildren) "/" INBOX') == (["\\HasNoChildren"], "INBOX")


def test_parse_gm_labels():
    meta = r'1 (X-GM-THRID 9 X-GM-MSGID 8 X-GM-LABELS ("\\Inbox" "\\Important" Compras "Hogar/Calefacci&APM-n") UID 5'
    assert parse_gm_labels(meta) == ["\\Inbox", "\\Important", "Compras", "Hogar/Calefacción"]
    assert parse_gm_labels("1 (UID 5)") == []
    assert parse_gm_labels("1 (X-GM-LABELS () UID 5)") == []


def test_parse_fetch():
    resp = [
        (b'1 (X-GM-THRID 111 X-GM-MSGID 222 X-GM-LABELS ("\\\\Inbox" Compras) UID 7 BODY[HEADER.FIELDS (FROM DATE SUBJECT)] {90}',
         b"From: =?utf-8?q?Tienda_Ejemplo?= <Ventas@Tienda.test>\r\n"
         b"Subject: =?utf-8?q?Tu_pedido_est=C3=A1_en_camino?=\r\n"
         b"Date: Mon, 14 Dec 2026 10:00:00 +0100\r\n"
         b"Message-ID: <CA+x=1@mail.tienda.test>\r\n\r\n"),
        b")",
    ]
    (m,) = parse_fetch(resp)
    assert (m.uid, m.msgid, m.thrid) == ("7", "222", "111")
    assert m.sender == "ventas@tienda.test"
    assert m.sender_display == "Tienda Ejemplo <ventas@tienda.test>"
    assert m.subject == "Tu pedido está en camino"
    assert m.user_labels == ["Compras"]
    assert m.message_id == "CA+x=1@mail.tienda.test"  # sin <>


def test_add_and_remove_label_send_gmail_store_commands():
    from roost.imap import GmailImap

    class Conn:
        calls = []

        def uid(self, *args):
            self.calls.append(args)
            return "OK", [b""]

    g = GmailImap.__new__(GmailImap)
    g.conn = Conn()
    g._known_labels = {"Por revisar", "Compras"}
    g.add_label(b"7", "Compras")
    g.remove_label("7", "Por revisar")
    assert g.conn.calls == [("STORE", b"7", "+X-GM-LABELS", '("Compras")'),
                            ("STORE", b"7", "-X-GM-LABELS", '("Por revisar")')]
