"""Herramientas del panel: cambios en masa con filtros y análisis del buzón.

- Acciones en masa (Papelera, archivar, marcar como leído, poner o quitar etiqueta) sobre los
  correos que cumplen un filtro: etiqueta, remitente, fechas, asunto, tamaño, categoría de Gmail...
  El filtro se traduce a una búsqueda de Gmail (X-GM-RAW). Los destacados nunca se tocan.
- Análisis (solo lectura): quién te manda más correo, los correos que más ocupan y los boletines
  de los que te puedes dar de baja (cabecera List-Unsubscribe; Roost no la pulsa).

Nada se borra para siempre: «Borrar» manda a la Papelera, de donde Gmail lo quita a los 30 días.
Cada función recibe una conexión abierta (GmailImap o el Gmail falso de las pruebas).
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field, fields
from datetime import date, timedelta
from urllib.parse import urlparse

from roost.classify import validate_label
from roost.learn import is_learnable_label

PROTECT = "-is:starred"  # siempre: los destacados no se tocan nunca
SAMPLE = 20  # correos de muestra por cuenta en la vista previa
MAX_SCAN = 2000  # correos (los más recientes) que lee cada análisis
TOP = 60  # filas de cada análisis

ACTIONS = (("trash", "Mover a la Papelera"), ("archive", "Archivar (sacar de la bandeja de entrada)"),
           ("read", "Marcar como leídos"), ("label", "Poner una etiqueta"),
           ("unlabel", "Quitarles la etiqueta del filtro"))
CATEGORIES = (("", "Cualquiera"), ("promotions", "Promociones"), ("social", "Social"),
              ("updates", "Notificaciones"), ("forums", "Foros"))
STATES = (("", "Leídos y sin leer"), ("unread", "Solo sin leer"), ("read", "Solo leídos"))
AGES = (("", "Cualquiera"), ("30d", "Más de 1 mes"), ("90d", "Más de 3 meses"), ("180d", "Más de 6 meses"),
        ("1y", "Más de 1 año"), ("2y", "Más de 2 años"), ("5y", "Más de 5 años"))
WHERE = (("", "En cualquier sitio"), ("inbox", "Solo en la bandeja de entrada"),
         ("nolabel", "Sin ninguna etiqueta tuya"), ("labeled", "Con alguna etiqueta tuya"))
DAYS = (("30", "30 días"), ("90", "3 meses"), ("365", "1 año"))
SIZES = (("2", "2 MB"), ("5", "5 MB"), ("10", "10 MB"), ("25", "25 MB"))

_SENDER_RE = re.compile(r"^[A-Za-z0-9._%+\-@]{1,200}$")


class ToolError(ValueError):
    """Filtro o acción no válidos. El mensaje se puede enseñar tal cual."""


def _clean(text: str, limit: int) -> str:
    """Texto libre para la búsqueda de Gmail: sin comillas, barras invertidas ni saltos de línea
    (irá dentro de la cadena entre comillas de X-GM-RAW)."""
    return " ".join(re.sub(r'["\\\r\n\t]', " ", text).split())[:limit]


def label_query(label: str) -> str:
    """Una etiqueta en la búsqueda de Gmail: en minúsculas y con guiones en vez de espacios y /."""
    return "label:" + re.sub(r"[\s/]+", "-", label.strip().lower())


@dataclass
class Filtro:
    label: str = ""
    sender: str = ""
    after: str = ""  # AAAA-MM-DD, incluido
    before: str = ""  # AAAA-MM-DD, incluido
    subject: str = ""
    state: str = ""
    attachment: bool = False
    min_mb: str = ""
    category: str = ""
    age: str = ""
    where: str = ""
    extra: str = ""  # búsqueda de Gmail adicional, tal cual la escribiría la persona

    @classmethod
    def from_form(cls, f: dict) -> "Filtro":
        """Lee y valida el filtro de un formulario (o de la consulta de una URL)."""
        def get(k):
            return str(f.get(k, "") or "").strip()

        flt = cls(label=get("label"), sender=get("sender").lower(), after=get("after"), before=get("before"),
                  subject=_clean(get("subject"), 200), state=get("state"), attachment=get("attachment") == "1",
                  min_mb=get("min_mb"), category=get("category"), age=get("age"), where=get("where"),
                  extra=_clean(get("extra"), 300))
        if flt.label:
            try:
                validate_label(flt.label)
            except ValueError as ex:
                raise ToolError(f"Etiqueta no válida: {ex}") from ex
        if flt.sender and not _SENDER_RE.match(flt.sender):
            raise ToolError("Remitente no válido: escribe una dirección (ana@ejemplo.com) o un dominio (ejemplo.com).")
        for k in ("after", "before"):
            if v := getattr(flt, k):
                try:
                    date.fromisoformat(v)
                except ValueError:
                    raise ToolError("Fecha no válida.") from None
        if flt.after and flt.before and flt.after > flt.before:
            raise ToolError("La fecha «desde» es posterior a «hasta».")
        if flt.min_mb and (not flt.min_mb.isdigit() or not 1 <= int(flt.min_mb) <= 50):
            raise ToolError("El tamaño mínimo va de 1 a 50 MB.")
        for k, opts in (("state", STATES), ("category", CATEGORIES), ("age", AGES), ("where", WHERE)):
            if getattr(flt, k) not in dict(opts):
                raise ToolError("Opción de filtro no válida.")
        return flt

    def to_form(self) -> dict:
        """Los campos con valor, para enlaces y campos ocultos (el inverso de from_form)."""
        out = {}
        for fl in fields(self):
            v = getattr(self, fl.name)
            if v:
                out[fl.name] = "1" if v is True else v
        return out

    def empty(self) -> bool:
        return not self.to_form()

    def raw(self, with_label: bool = False) -> str:
        """La búsqueda de Gmail. La etiqueta no va (se busca dentro de su carpeta) salvo con
        `with_label` (para buscar desde otra carpeta, al archivar)."""
        q = []
        if with_label and self.label:
            q.append(label_query(self.label))
        if self.sender:
            q.append(f"from:{self.sender}")
        if self.after:
            q.append("after:" + self.after.replace("-", "/"))
        if self.before:  # before: de Gmail no incluye ese día; aquí sí
            q.append("before:" + (date.fromisoformat(self.before) + timedelta(days=1)).strftime("%Y/%m/%d"))
        if self.subject:
            q.append(f"subject:({self.subject})")
        q += {"unread": ["is:unread"], "read": ["is:read"]}.get(self.state, [])
        if self.attachment:
            q.append("has:attachment")
        if self.min_mb:
            q.append(f"larger:{int(self.min_mb)}M")
        if self.category:
            q.append(f"category:{self.category}")
        if self.age:
            q.append(f"older_than:{self.age}")
        q += {"inbox": ["in:inbox"], "nolabel": ["has:nouserlabels"], "labeled": ["has:userlabels"]}.get(self.where, [])
        if self.extra:
            q.append(f"({self.extra})")
        q.append(PROTECT)
        return " ".join(q)

    def describe(self) -> list[str]:
        """El filtro en palabras, para la vista previa."""
        out = []
        if self.label:
            out.append(f"Etiqueta «{self.label}»")
        if self.sender:
            out.append(f"De {self.sender}")
        if self.after or self.before:
            def d(v):
                return date.fromisoformat(v).strftime("%d/%m/%Y")
            out.append(" ".join(x for x in (f"desde el {d(self.after)}" if self.after else "",
                                            f"hasta el {d(self.before)}" if self.before else "") if x).capitalize())
        if self.subject:
            out.append(f"Asunto con «{self.subject}»")
        if self.state:
            out.append(dict(STATES)[self.state])
        if self.attachment:
            out.append("Con adjuntos")
        if self.min_mb:
            out.append(f"De más de {self.min_mb} MB")
        if self.category:
            out.append(f"Categoría {dict(CATEGORIES)[self.category]}")
        if self.age:
            out.append(dict(AGES)[self.age])
        if self.where:
            out.append(dict(WHERE)[self.where])
        if self.extra:
            out.append(f"Búsqueda extra: {self.extra}")
        return out


def _q(raw: str) -> str:
    return f'"{raw}"'


def _open(g, flt: Filtro, readonly: bool) -> bool:
    """Abre la carpeta donde se busca: la de la etiqueta o «Todos». False si no existe."""
    return g.select(flt.label, readonly=readonly) if flt.label else g.select_all_mail(readonly=readonly)


@dataclass
class Preview:
    account: str
    total: int = 0
    sample: list = field(default_factory=list)  # Message, los más recientes primero
    missing_label: bool = False


def preview(g, account: str, flt: Filtro) -> Preview:
    """Cuántos correos cumplen el filtro y los SAMPLE más recientes. Solo lectura."""
    p = Preview(account)
    if not _open(g, flt, readonly=True):
        if not flt.label:
            raise ToolError("«Todos» no está visible por IMAP en esta cuenta (ajustes de Gmail, «Etiquetas»).")
        p.missing_label = True
        return p
    uids = g.search("X-GM-RAW", _q(flt.raw()))
    p.total = len(uids)
    p.sample = list(reversed(g.fetch(uids[-SAMPLE:], with_subject=True)))
    return p


def check(flt: Filtro, action: str, new_label: str = "") -> None:
    """Comprueba la acción antes de tocar Gmail. Lanza ToolError."""
    if action not in dict(ACTIONS):
        raise ToolError("Acción no válida.")
    if flt.empty():
        raise ToolError("Pon al menos un filtro: sin ninguno afectaría a todo el buzón.")
    if action == "label":
        try:
            validate_label(new_label)
        except ValueError as ex:
            raise ToolError(f"Etiqueta nueva no válida: {ex}") from ex
        if not is_learnable_label(new_label):
            raise ToolError("Esa etiqueta no se puede poner.")
        if new_label == flt.label:
            raise ToolError("Esos correos ya tienen esa etiqueta.")
    if action == "unlabel" and not flt.label:
        raise ToolError("Para quitar una etiqueta, elígela en el filtro «Etiqueta».")


def history_args(action: str, flt: Filtro, new_label: str = "") -> tuple[str, str]:
    """(etiqueta que se pone, etiqueta que se quita) de una acción, para el historial."""
    return {"archive": ("", "\\Inbox"), "label": (new_label, ""), "unlabel": ("", flt.label)}.get(action, ("", ""))


def history_detail(flt: Filtro) -> str:
    """El filtro en palabras para el historial, sin el texto del asunto ni de la búsqueda extra."""
    out = []
    for d in flt.describe():
        if d.startswith("Asunto con"):
            d = "Filtro por asunto"
        elif d.startswith("Búsqueda extra"):
            d = "Búsqueda extra"
        out.append(d)
    return " · ".join(out)


def run(g, flt: Filtro, action: str, new_label: str = "", seen: int | None = None,
        log: list | None = None) -> int:
    """Aplica `action` a los correos que cumplen el filtro. Devuelve cuántos.
    `seen`: cuántos salían en la vista previa; si ahora hay bastantes más, no hace nada (el
    filtro abarca otros correos de los que se vieron).
    `log`: si se da, se le añaden (X-GM-MSGID, etiquetas de antes) de los correos que cambian de
    verdad, para el historial (y poder deshacerlo)."""
    check(flt, action, new_label)
    if action in ("archive", "unlabel") and not g.special_folder("\\All"):
        # Sin «Todos» visible, sacar un correo de su última carpeta podría borrarlo (ajuste de Gmail).
        raise ToolError("«Todos» no está visible por IMAP en esta cuenta (ajustes de Gmail, «Etiquetas»).")

    if action == "archive":  # se archiva sacándolo de INBOX: se busca allí, con la etiqueta en la búsqueda
        if not g.select("INBOX", readonly=False):
            raise ToolError("No se pudo abrir la bandeja de entrada.")
        uids = g.search("X-GM-RAW", _q(flt.raw(with_label=True)))
    else:
        if not _open(g, flt, readonly=False):
            if flt.label:
                return 0  # esa etiqueta no existe en esta cuenta
            raise ToolError("«Todos» no está visible por IMAP en esta cuenta (ajustes de Gmail, «Etiquetas»).")
        uids = g.search("X-GM-RAW", _q(flt.raw()))
    if seen is not None and len(uids) > seen + max(20, seen // 20):
        raise ToolError(f"Ahora son {len(uids)} correos y en la vista previa eran {seen}. "
                        "Repite la vista previa antes de seguir.")
    if not uids:
        return 0
    if log is not None:
        for m in g.label_info(uids):
            if action == "read" and not m.unread:
                continue  # ya estaba leído: deshacer no debe marcarlo como no leído
            if action == "label" and new_label in m.labels:
                continue  # ya la tenía: deshacer no debe quitársela
            log.append((m.msgid, [lab for lab in m.labels if lab == "\\Inbox" or not lab.startswith("\\")]
                        if action == "trash" else []))
    if action == "trash":
        g.trash_many(uids)
    elif action == "read":
        g.flag_many(uids, "\\Seen")
    elif action == "label":
        g.label_many(uids, new_label)
    else:  # archive (en INBOX) o unlabel (en la carpeta de la etiqueta)
        g.expunge_many(uids)
    return len(uids)


def done_text(action: str, n: int, new_label: str = "", label: str = "") -> str:
    s = "" if n == 1 else "s"
    if action == "trash":
        return f"{n} correo{s} a la Papelera (se pueden recuperar durante 30 días)."
    if action == "archive":
        return f"{n} correo{s} archivado{s}."
    if action == "read":
        return f"{n} correo{s} marcado{s} como leído{s}."
    if action == "label":
        return f"{n} correo{s} con la etiqueta «{new_label}»."
    return f"Quitada la etiqueta «{label}» a {n} correo{s}."


# ---------- Análisis (solo lectura) ----------

def _scan(g, raw: str, limit: int = MAX_SCAN) -> tuple[int, list]:
    """(total que cumplen, los `limit` más recientes con tamaño y List-Unsubscribe), desde «Todos»."""
    if not g.select_all_mail(readonly=True):
        raise ToolError("«Todos» no está visible por IMAP en esta cuenta (ajustes de Gmail, «Etiquetas»).")
    uids = g.search("X-GM-RAW", _q(raw))
    return len(uids), g.fetch(uids[-limit:], with_subject=True, details=True)


@dataclass
class SenderRow:
    sender: str
    name: str = ""
    count: int = 0
    size: int = 0
    unread: int = 0
    last: str = ""  # cabecera Date del más reciente
    unsubscribe: str = ""  # mejor enlace de baja ("" si no hay)


def _group(msgs) -> list[SenderRow]:
    rows: dict[str, SenderRow] = {}
    for m in msgs:  # de más antiguo a más reciente: el último gana (nombre, fecha, enlace)
        if not m.sender:
            continue
        r = rows.setdefault(m.sender, SenderRow(m.sender))
        r.count += 1
        r.size += m.size
        r.unread += m.unread
        name = m.sender_display.removesuffix(f" <{m.sender}>")
        r.name = name if name != m.sender else r.name
        r.last = m.date or r.last
        r.unsubscribe = unsubscribe_link(m.unsubscribe) or r.unsubscribe
    return list(rows.values())


def top_senders(g, days: int) -> tuple[int, int, list[SenderRow]]:
    """(correos que cumplen, cuántos se han leído, remitentes de más a menos correos) de los últimos
    `days` días, sin los que envías tú."""
    total, msgs = _scan(g, f"newer_than:{int(days)}d -from:me")
    rows = sorted(_group(msgs), key=lambda r: (-r.count, -r.size, r.sender))
    return total, len(msgs), rows[:TOP]


def heavy(g, min_mb: int) -> tuple[int, int, list]:
    """(correos de más de `min_mb` MB, leídos, los más pesados primero). Destacados incluidos: solo se miran."""
    total, msgs = _scan(g, f"larger:{int(min_mb)}M", limit=1000)
    return total, len(msgs), sorted(msgs, key=lambda m: -m.size)[:TOP * 2]


def newsletters(g, days: int) -> tuple[int, int, list[SenderRow]]:
    """Remitentes con enlace de baja (List-Unsubscribe) en los últimos `days` días."""
    total, msgs = _scan(g, f"newer_than:{int(days)}d -from:me")
    rows = [r for r in _group(msgs) if r.unsubscribe]
    return total, len(msgs), sorted(rows, key=lambda r: (-r.count, r.sender))[:TOP]


def unsubscribe_link(header: str) -> str:
    """El mejor enlace de List-Unsubscribe: https antes que mailto; "" si no hay ninguno válido.
    Viene del correo, así que solo se aceptan esos dos esquemas (nada de javascript: ni similares)."""
    best = ""
    for item in re.findall(r"<([^<>\s]{1,2000})>", header or ""):
        u = urlparse(item)
        if u.scheme == "https" and u.netloc:
            return item
        if u.scheme == "mailto" and u.path and not best:
            best = item
    return best


def human_size(n: int) -> str:
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f} GB"
    if n >= 1024 ** 2:
        return f"{n / 1024 ** 2:.1f} MB"
    return f"{max(n, 0) / 1024:.0f} KB"
