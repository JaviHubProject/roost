"""Cliente IMAP mínimo para Gmail (contraseña de aplicación + extensiones X-GM-*).

Solo pide cabeceras (FROM, SUBJECT, DATE) y metadatos de Gmail; nunca descarga
el cuerpo de los correos. Todas las lecturas usan BODY.PEEK, que no marca como leído.
"""

from __future__ import annotations

import base64
import email
import imaplib
import re
import ssl
from dataclasses import dataclass, field

from roost.classify import decode_header, parse_sender

FETCH_BATCH = 200


# ---------- Modified UTF-7 (RFC 3501 §5.1.3) ----------

def utf7_encode(s: str) -> str:
    out, buf = [], []

    def flush():
        if buf:
            b = "".join(buf).encode("utf-16-be")
            out.append("&" + base64.b64encode(b).decode().rstrip("=").replace("/", ",") + "-")
            buf.clear()

    for ch in s:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            buf.append(ch)
    flush()
    return "".join(out)


def utf7_decode(s: str) -> str:
    def repl(m):
        chunk = m.group(1)
        if chunk == "":
            return "&"
        b64 = chunk.replace(",", "/")
        b64 += "=" * (-len(b64) % 4)
        return base64.b64decode(b64).decode("utf-16-be")

    return re.sub(r"&([^-]*)-", repl, s)


def quote_mailbox(name: str) -> str:
    enc = utf7_encode(name).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{enc}"'


# ---------- Parseo de respuestas ----------

_LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>"(?:[^"\\]|\\.)*"|\S+)$')
_TOKEN_RE = re.compile(r'"((?:[^"\\]|\\.)*)"|(\S+)')


def parse_list_line(line: bytes) -> tuple[list[str], str] | None:
    m = _LIST_RE.search(line)
    if not m:
        return None
    flags = m.group("flags").decode().split()
    name = m.group("name").decode()
    if name.startswith('"'):
        name = re.sub(r"\\(.)", r"\1", name[1:-1])
    return flags, utf7_decode(name)


def parse_gm_labels(meta: str) -> list[str]:
    m = re.search(r"X-GM-LABELS \((.*?)\)(?: |$|\))", meta)
    if not m:
        return []
    out = []
    for q, a in _TOKEN_RE.findall(m.group(1)):
        tok = re.sub(r"\\(.)", r"\1", q) if q else a
        out.append(utf7_decode(tok))
    return out


@dataclass
class Message:
    uid: str
    msgid: str = ""
    thrid: str = ""
    labels: list[str] = field(default_factory=list)
    sender: str = ""
    sender_display: str = ""
    subject: str = ""
    date: str = ""  # cabecera Date tal cual
    size: int = 0  # bytes (RFC822.SIZE), solo si se pidió con details
    unsubscribe: str = ""  # cabecera List-Unsubscribe tal cual, solo si se pidió con details
    unread: bool = False  # sin \\Seen; solo si se pidió con details

    @property
    def user_labels(self) -> list[str]:
        """Etiquetas puestas por la persona (las del sistema empiezan por \\)."""
        return [l for l in self.labels if not l.startswith("\\")]


def parse_fetch(resp: list) -> list[Message]:
    msgs = []
    for item in resp:
        if not isinstance(item, tuple):
            continue
        meta = item[0].decode(errors="replace")
        uid = re.search(r"UID (\d+)", meta)
        if not uid:
            continue
        m = Message(uid=uid.group(1))
        if g := re.search(r"X-GM-MSGID (\d+)", meta):
            m.msgid = g.group(1)
        if g := re.search(r"X-GM-THRID (\d+)", meta):
            m.thrid = g.group(1)
        if g := re.search(r"RFC822\.SIZE (\d+)", meta):
            m.size = int(g.group(1))
        if g := re.search(r"(?<![-\w])FLAGS \(([^)]*)\)", meta):
            m.unread = "\\Seen" not in g.group(1).split()
        m.labels = parse_gm_labels(meta)
        hdr = email.message_from_bytes(item[1])
        frm = hdr.get("From", "")
        m.sender = parse_sender(frm)
        name, _ = email.utils.parseaddr(decode_header(frm))
        m.sender_display = f"{name} <{m.sender}>" if name else m.sender
        m.subject = decode_header(hdr.get("Subject", ""))
        m.date = hdr.get("Date", "") or ""
        m.unsubscribe = " ".join((hdr.get("List-Unsubscribe", "") or "").split())
        msgs.append(m)
    return msgs


def parse_label_info(resp: list) -> list[Message]:
    """Respuesta de FETCH (X-GM-MSGID X-GM-LABELS FLAGS), sin cabeceras."""
    out = []
    for item in resp:
        raw = item[0] if isinstance(item, tuple) else item
        if not isinstance(raw, bytes):
            continue
        meta = raw.decode(errors="replace")
        uid = re.search(r"UID (\d+)", meta)
        if not uid:
            continue
        m = Message(uid=uid.group(1))
        if g := re.search(r"X-GM-MSGID (\d+)", meta):
            m.msgid = g.group(1)
        if g := re.search(r"(?<![-\w])FLAGS \(([^)]*)\)", meta):
            m.unread = "\\Seen" not in g.group(1).split()
        m.labels = parse_gm_labels(meta)
        out.append(m)
    return out


class ImapError(Exception):
    pass


class GmailImap:
    """Conexión a una cuenta. Úsala con `with GmailImap(...) as g:`."""

    def __init__(self, host: str, port: int, user: str, password: str, timeout: int = 60):
        self.host, self.port, self.user = host, port, user
        self._password = password.replace(" ", "")
        self.timeout = timeout
        self.conn: imaplib.IMAP4_SSL | None = None
        self._known_labels: set[str] | None = None

    def __enter__(self):
        ctx = ssl.create_default_context()
        try:
            self.conn = imaplib.IMAP4_SSL(self.host, self.port, ssl_context=ctx, timeout=self.timeout)
            self.conn.login(self.user, self._password)
        except imaplib.IMAP4.error as e:
            raise ImapError(f"{self.user}: no se pudo iniciar sesión ({e})") from None
        return self

    def __exit__(self, *exc):
        try:
            if self.conn:
                self.conn.logout()
        except Exception:
            pass

    def _ok(self, typ, data, what):
        if typ != "OK":
            raise ImapError(f"{what}: {data!r}")
        return data

    def list_labels(self) -> list[str]:
        data = self._ok(*self.conn.list(), "LIST")
        out = []
        for line in data:
            if not isinstance(line, bytes):
                continue
            parsed = parse_list_line(line)
            if parsed and "\\Noselect" not in parsed[0]:
                out.append(parsed[1])
        self._known_labels = set(out)
        return out

    def select(self, mailbox: str, readonly: bool = True) -> bool:
        typ, _ = self.conn.select(quote_mailbox(mailbox), readonly=readonly)
        return typ == "OK"

    def select_starred(self) -> bool:
        """Selecciona la carpeta de destacados, sea cual sea el idioma de Gmail."""
        for line in self._ok(*self.conn.list(), "LIST"):
            parsed = parse_list_line(line) if isinstance(line, bytes) else None
            if parsed and "\\Flagged" in parsed[0]:
                return self.select(parsed[1])
        return False

    def special_folder(self, flag: str) -> str:
        """Nombre de la carpeta especial con ese atributo (\\All, \\Trash...), sea cual sea el idioma
        de Gmail; "" si no está visible por IMAP."""
        for line in self._ok(*self.conn.list(), "LIST"):
            parsed = parse_list_line(line) if isinstance(line, bytes) else None
            if parsed and flag in parsed[0]:
                return parsed[1]
        return ""

    def select_all_mail(self, readonly: bool = True) -> bool:
        """Selecciona "Todos" (\\All), sea cual sea el idioma de Gmail."""
        name = self.special_folder("\\All")
        return bool(name) and self.select(name, readonly=readonly)

    # ----- Herramientas: cambios en lote sobre los UID de la carpeta abierta (con escritura) -----

    def trash_many(self, uids: list[bytes]) -> None:
        """Manda los correos a la Papelera de Gmail (se recuperan durante 30 días): UID MOVE a la
        carpeta \\Trash, que en Gmail quita el correo de todas sus etiquetas."""
        trash = self.special_folder("\\Trash")
        if not trash:
            raise ImapError("La Papelera no está visible por IMAP (ajustes de Gmail, «Etiquetas»).")
        for i in range(0, len(uids), FETCH_BATCH):
            self._ok(*self.conn.uid("MOVE", b",".join(uids[i:i + FETCH_BATCH]), quote_mailbox(trash)), "MOVE")

    def flag_many(self, uids: list[bytes], flag: str) -> None:
        for i in range(0, len(uids), FETCH_BATCH):
            self._ok(*self.conn.uid("STORE", b",".join(uids[i:i + FETCH_BATCH]), "+FLAGS", f"({flag})"), "STORE")

    def label_many(self, uids: list[bytes], label: str) -> None:
        self.ensure_label(label)
        for i in range(0, len(uids), FETCH_BATCH):
            self._ok(*self.conn.uid("STORE", b",".join(uids[i:i + FETCH_BATCH]), "+X-GM-LABELS",
                                    f"({quote_mailbox(label)})"), "STORE")

    def expunge_many(self, uids: list[bytes]) -> None:
        """Saca los correos de la carpeta abierta (\\Deleted y UID EXPUNGE solo de esos UID). En Gmail,
        en una etiqueta se la quita y en INBOX los archiva; el correo sigue en «Todos». Quien llama
        debe comprobar antes que «Todos» está visible por IMAP (si no, Gmail haría lo que diga su
        ajuste para borrados)."""
        for i in range(0, len(uids), FETCH_BATCH):
            chunk = b",".join(uids[i:i + FETCH_BATCH])
            self._ok(*self.conn.uid("STORE", chunk, "+FLAGS", "(\\Deleted)"), "STORE")
            self._ok(*self.conn.uid("EXPUNGE", chunk), "EXPUNGE")

    def search(self, *criteria: str) -> list[bytes]:
        data = self._ok(*self.conn.uid("SEARCH", None, *criteria), "SEARCH")
        return data[0].split() if data and data[0] else []

    def search_recent_inbox(self, days: int) -> list[bytes]:
        return self.search("X-GM-RAW", f'"in:inbox newer_than:{int(days)}d"')

    def fetch(self, uids: list[bytes], with_subject: bool = False, details: bool = False) -> list[Message]:
        """`details`: también el tamaño, si está leído y la cabecera List-Unsubscribe (para Herramientas)."""
        fields = "FROM DATE SUBJECT" if with_subject else "FROM DATE"
        size = ""
        if details:
            fields, size = fields + " LIST-UNSUBSCRIBE", " RFC822.SIZE FLAGS"
        out = []
        for i in range(0, len(uids), FETCH_BATCH):
            chunk = b",".join(uids[i:i + FETCH_BATCH])
            data = self._ok(*self.conn.uid(
                "FETCH", chunk,
                f"(X-GM-MSGID X-GM-THRID X-GM-LABELS{size} BODY.PEEK[HEADER.FIELDS ({fields})])"), "FETCH")
            out += parse_fetch(data)
        return out

    def thread_ids(self, uids: list[bytes]) -> set[str]:
        out = set()
        for i in range(0, len(uids), FETCH_BATCH):
            data = self._ok(*self.conn.uid("FETCH", b",".join(uids[i:i + FETCH_BATCH]), "(X-GM-THRID)"),
                            "FETCH")
            for item in data:
                raw = item[0] if isinstance(item, tuple) else item
                if isinstance(raw, bytes) and (m := re.search(rb"X-GM-THRID (\d+)", raw)):
                    out.add(m.group(1).decode())
        return out

    def ensure_label(self, label: str) -> None:
        if self._known_labels is None:
            self.list_labels()
        parts = label.split("/")
        for i in range(1, len(parts) + 1):
            p = "/".join(parts[:i])
            if p not in self._known_labels:
                self.conn.create(quote_mailbox(p))  # si ya existe, Gmail responde NO: da igual
                self._known_labels.add(p)

    def add_label(self, uid: bytes | str, label: str) -> None:
        uid = uid if isinstance(uid, bytes) else uid.encode()
        self.ensure_label(label)
        self._ok(*self.conn.uid("STORE", uid, "+X-GM-LABELS", f"({quote_mailbox(label)})"), "STORE")

    def remove_label(self, uid: bytes | str, label: str) -> None:
        uid = uid if isinstance(uid, bytes) else uid.encode()
        self._ok(*self.conn.uid("STORE", uid, "-X-GM-LABELS", f"({quote_mailbox(label)})"), "STORE")

    def labels_of(self, uid: bytes | str) -> list[str]:
        """Etiquetas que tiene ahora el correo `uid` de la carpeta abierta (se leen de Gmail otra vez)."""
        uid = uid if isinstance(uid, bytes) else uid.encode()
        for item in self._ok(*self.conn.uid("FETCH", uid, "(X-GM-LABELS)"), "FETCH"):
            raw = item[0] if isinstance(item, tuple) else item
            if isinstance(raw, bytes) and b"X-GM-LABELS" in raw:
                return parse_gm_labels(raw.decode(errors="replace"))
        return []

    def drop_from_label(self, label: str, msgid: str) -> bool:
        """Quita `label` a un correo como lo documenta Gmail para IMAP: en la carpeta de esa etiqueta,
        \\Deleted y UID EXPUNGE de ese correo solo (Gmail le quita la etiqueta; el correo sigue en sus
        otras carpetas). Para cuando -X-GM-LABELS responde OK y no la quita. Quien llama debe
        asegurarse de que el correo sigue en otra carpeta visible: si fuera la última, Gmail aplicaría
        lo que diga su ajuste de IMAP para borrados. Deja abierta «Todos» con escritura y comprueba
        que la etiqueta ya no está."""
        try:
            if not self.select(label, readonly=False):
                return False
            uids = self.search("X-GM-MSGID", msgid)
            if uids:
                self._ok(*self.conn.uid("STORE", uids[0], "+FLAGS", "(\\Deleted)"), "STORE")
                self._ok(*self.conn.uid("EXPUNGE", uids[0]), "EXPUNGE")  # solo ese UID (UIDPLUS)
        finally:
            self.select_all_mail(readonly=False)
        uids = self.search("X-GM-MSGID", msgid)
        return bool(uids) and label not in self.labels_of(uids[0])

    def label_info(self, uids: list[bytes]) -> list[Message]:
        """Solo id, etiquetas y si está leído (sin cabeceras): para apuntar en el historial cómo
        estaban los correos antes de cambiarlos."""
        out = []
        for i in range(0, len(uids), FETCH_BATCH):
            data = self._ok(*self.conn.uid("FETCH", b",".join(uids[i:i + FETCH_BATCH]),
                                           "(X-GM-MSGID X-GM-LABELS FLAGS)"), "FETCH")
            out += parse_label_info(data)
        return out

    @staticmethod
    def _label_arg(label: str) -> str:
        """Las etiquetas de sistema (\\Inbox, \\Important...) van tal cual; las tuyas, entre comillas."""
        return label if label.startswith("\\") else quote_mailbox(label)

    def change_labels(self, uids: list[bytes], add: str = "", remove: str = "") -> None:
        """Pone `add` y quita `remove` (cualquiera puede ser "\\Inbox") a muchos correos de la carpeta
        abierta. Como relabel_many, úsalo desde «Todos»: Gmail no quita la etiqueta de la carpeta abierta."""
        if add and not add.startswith("\\"):
            self.ensure_label(add)
        for i in range(0, len(uids), FETCH_BATCH):
            chunk = b",".join(uids[i:i + FETCH_BATCH])
            if add:
                self._ok(*self.conn.uid("STORE", chunk, "+X-GM-LABELS", f"({self._label_arg(add)})"), "STORE")
            if remove:
                self._ok(*self.conn.uid("STORE", chunk, "-X-GM-LABELS", f"({self._label_arg(remove)})"), "STORE")

    def unflag_many(self, uids: list[bytes], flag: str) -> None:
        for i in range(0, len(uids), FETCH_BATCH):
            self._ok(*self.conn.uid("STORE", b",".join(uids[i:i + FETCH_BATCH]), "-FLAGS", f"({flag})"), "STORE")

    def move_to(self, uids: list[bytes], mailbox: str) -> None:
        """UID MOVE de la carpeta abierta a `mailbox` (para sacar correos de la Papelera)."""
        for i in range(0, len(uids), FETCH_BATCH):
            self._ok(*self.conn.uid("MOVE", b",".join(uids[i:i + FETCH_BATCH]), quote_mailbox(mailbox)), "MOVE")

    # ----- IDLE: avisos de correo nuevo -----

    def supports_idle(self) -> bool:
        """IDLE necesita Python 3.14 o posterior (imaplib.IMAP4.idle) y que el servidor lo anuncie."""
        return hasattr(self.conn, "idle") and "IDLE" in getattr(self.conn, "capabilities", ())

    def wait_new_mail(self, seconds: int) -> bool:
        """Espera hasta `seconds` a que llegue correo a la carpeta abierta. True si ha llegado.
        La conexión debe abrirse con un timeout mayor que `seconds`."""
        with self.conn.idle(duration=seconds) as idler:
            for typ, _ in idler:
                if typ == "EXISTS":
                    return True
        return False

    def relabel_many(self, uids: list[bytes], add: str, remove: str = "") -> None:
        """Pone `add` (y quita `remove`) a muchos correos, de FETCH_BATCH en FETCH_BATCH por orden.
        La carpeta abierta no debe ser `remove` (Gmail no la quitaría): úsalo desde «Todos»."""
        self.ensure_label(add)
        for i in range(0, len(uids), FETCH_BATCH):
            chunk = b",".join(uids[i:i + FETCH_BATCH])
            self._ok(*self.conn.uid("STORE", chunk, "+X-GM-LABELS", f"({quote_mailbox(add)})"), "STORE")
            if remove:
                self._ok(*self.conn.uid("STORE", chunk, "-X-GM-LABELS", f"({quote_mailbox(remove)})"), "STORE")
