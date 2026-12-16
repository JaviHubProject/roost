"""Gmail falso en memoria con la misma interfaz que roost.imap.GmailImap."""

from dataclasses import replace

from roost.imap import Message


class FakeGmail:
    def __init__(self, messages: list[Message], starred_threads=(), inbox_uids=None):
        self.messages = {m.uid: m for m in messages}
        self.starred_threads = set(starred_threads)
        self.inbox_uids = inbox_uids  # None = todos los que tienen \Inbox
        self.selected = None
        self.readonly = None
        self.stored = []  # (uid, etiqueta)
        self.removed = []  # (uid, etiqueta)
        # Como pasó con Gmail de verdad: -X-GM-LABELS desde «Todos» responde OK y no quita la etiqueta.
        self.sticky_remove = False
        self.drop_works = True  # \Deleted + UID EXPUNGE en la carpeta de la etiqueta sí la quita
        self.dropped = []  # (msgid, etiqueta)
        self.raw_queries = []  # búsquedas X-GM-RAW de Herramientas
        self.trashed = []  # uid
        self.trash_box = {}  # uid -> Message: lo que está en la Papelera (sin etiquetas, como en Gmail)
        self.expunged = []  # (carpeta, uid)
        self.special = {"\\All": "[Gmail]/Todos", "\\Trash": "[Gmail]/Papelera"}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def list_labels(self):
        labels = {"INBOX", "[Gmail]/Enviados", "[Gmail]/Destacados"}
        for m in self.messages.values():
            labels |= set(m.user_labels)
        return sorted(labels)

    def select(self, mailbox, readonly=True):
        self.selected, self.readonly = mailbox, readonly
        return True

    def select_starred(self):
        self.selected = "STARRED"
        return True

    def select_all_mail(self, readonly=True):
        self.selected, self.readonly = "ALL", readonly
        return True

    @staticmethod
    def _raw_match(m, raw):
        """Lo justo de la búsqueda de Gmail para probar Herramientas; el resto de términos se ignora."""
        for term in raw.split():
            if term.startswith("from:") and term[5:] != "me" and term[5:] not in m.sender:
                return False
            if term == "-is:starred" and "\\Starred" in m.labels:
                return False
            if term == "in:inbox" and "\\Inbox" not in m.labels:
                return False
            if term.startswith("larger:") and m.size < int(term[7:-1]) * 1024 * 1024:
                return False
            if term.startswith("label:") and term[6:] not in [l.lower().replace(" ", "-").replace("/", "-")
                                                              for l in m.user_labels]:
                return False
        return True

    def _in_selected(self, all_mail=False):
        for m in self.messages.values():
            if self.selected == "ALL" and (all_mail or m.user_labels):  # como has:userlabels
                yield m
            elif self.selected == "INBOX" and "\\Inbox" in m.labels:
                yield m
            elif self.selected == "STARRED" and "\\Starred" in m.labels:
                yield m
            elif self.selected in m.labels:
                yield m
        if self.selected == self.special.get("\\Trash"):
            yield from self.trash_box.values()

    def search(self, *criteria):
        if len(criteria) == 2 and criteria[0] == "X-GM-RAW" and any(
                k in criteria[1] for k in ("-is:starred", "-from:me", "larger:")):
            self.raw_queries.append(criteria[1])
            return [m.uid.encode() for m in self._in_selected(all_mail=True) if self._raw_match(m, criteria[1][1:-1])]
        if len(criteria) == 2 and criteria[0] == "X-GM-RAW" and criteria[1].startswith('"from:'):
            # Como Gmail, from: es una búsqueda aproximada: también encuentra direcciones que lo contienen.
            who = criteria[1][len('"from:'):-1]
            pool = self.messages.values() if self.selected == "ALL" else self._in_selected()
            return [m.uid.encode() for m in pool if who in m.sender]
        if len(criteria) == 2 and criteria[0] == "X-GM-MSGID":  # en «Todos», todos los correos
            return [m.uid.encode() for m in self._in_selected(all_mail=True) if m.msgid == criteria[1]]
        found = list(self._in_selected())
        return [m.uid.encode() for m in found]

    def search_recent_inbox(self, days):
        return [m.uid.encode() for m in self._in_selected()]

    def fetch(self, uids, with_subject=False, details=False):
        # Como Gmail: sin with_subject no llega el asunto. La copia comparte la lista de etiquetas.
        found = [self.messages[u.decode()] for u in uids if u.decode() in self.messages]
        return found if with_subject else [replace(m, subject="") for m in found]

    def thread_ids(self, uids):
        return {self.messages[u.decode()].thrid for u in uids} | self.starred_threads

    def add_label(self, uid, label):
        assert not self.readonly, "no se puede etiquetar en modo solo lectura"
        uid = uid.decode() if isinstance(uid, bytes) else uid
        self.stored.append((uid, label))
        self.messages[uid].labels.append(label)

    def remove_label(self, uid, label):
        assert not self.readonly, "no se puede quitar una etiqueta en modo solo lectura"
        uid = uid.decode() if isinstance(uid, bytes) else uid
        if label == self.selected:
            return  # Gmail responde OK pero no quita la etiqueta de la carpeta abierta
        if self.sticky_remove and self.selected == "ALL":
            return
        self.removed.append((uid, label))
        self.messages[uid].labels.remove(label)


    def special_folder(self, flag):
        return self.special.get(flag, "")

    def trash_many(self, uids):
        assert not self.readonly
        for u in uids:
            m = self.messages.pop(u.decode())
            self.trashed.append(m.uid)
            self.trash_box[m.uid] = replace(m, labels=[])

    def flag_many(self, uids, flag):
        assert not self.readonly and flag == "\\Seen"
        for u in uids:
            self.messages[u.decode()].unread = False

    def label_many(self, uids, label):
        for u in uids:
            self.add_label(u, label)

    def expunge_many(self, uids):
        assert not self.readonly
        folder = "\\Inbox" if self.selected == "INBOX" else self.selected
        for u in uids:
            self.messages[u.decode()].labels.remove(folder)
            self.expunged.append((self.selected, u.decode()))

    def labels_of(self, uid):
        return list(self.messages[uid.decode() if isinstance(uid, bytes) else uid].labels)

    def drop_from_label(self, label, msgid):
        m = next((m for m in self.messages.values() if m.msgid == msgid), None)
        if m and label in m.labels and self.drop_works:
            m.labels.remove(label)
            self.dropped.append((msgid, label))
        self.selected, self.readonly = "ALL", False  # como el real: deja abierta «Todos»
        return bool(m) and label not in m.labels

    def label_info(self, uids):
        found = [self.messages[u.decode()] for u in uids if u.decode() in self.messages]
        return [replace(m, labels=list(m.labels), subject="") for m in found]

    def change_labels(self, uids, add="", remove=""):
        assert not self.readonly
        for u in uids:
            m = self.messages[u.decode() if isinstance(u, bytes) else u]
            if add and add not in m.labels:
                m.labels.append(add)
                self.stored.append((m.uid, add))
            if remove and remove in m.labels and remove != self.selected:
                if self.sticky_remove and self.selected == "ALL":
                    continue
                m.labels.remove(remove)
                self.removed.append((m.uid, remove))

    def unflag_many(self, uids, flag):
        assert not self.readonly and flag == "\\Seen"
        for u in uids:
            self.messages[u.decode()].unread = True

    def move_to(self, uids, mailbox):
        assert not self.readonly and self.selected == self.special.get("\\Trash")
        for u in uids:
            m = self.trash_box.pop(u.decode())
            m.labels = ["\\Inbox"] if mailbox == "INBOX" else [mailbox]
            self.messages[m.uid] = m

    def ensure_label(self, label):
        pass

    # IDLE: `new_mail` es lo que devuelve cada espera (True = ha llegado correo).
    idle = True
    new_mail = ()

    def supports_idle(self):
        return self.idle

    def wait_new_mail(self, seconds):
        self.waits = getattr(self, "waits", 0) + 1
        if self.waits > len(self.new_mail):
            raise OSError("fin de la prueba")
        return self.new_mail[self.waits - 1]

    def relabel_many(self, uids, add, remove=""):
        for u in uids:
            self.add_label(u, add)
            if remove and remove in self.messages[u.decode() if isinstance(u, bytes) else u].labels:
                self.remove_label(u, remove)


def msg(uid, sender, labels=("\\Inbox",), thrid=None, date="Mon, 14 Dec 2026 10:00:00 +0000", subject=None):
    return Message(uid=str(uid), msgid=f"g{uid}", thrid=thrid or f"t{uid}", labels=list(labels),
                   sender=sender, sender_display=sender, subject=subject or f"Asunto {uid}", date=date)

