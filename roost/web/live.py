"""Recuento por etiqueta leído en vivo de Gmail, con caché en memoria.

El panel lo usa en la página de estadísticas: solo cuenta (UID SEARCH), no
descarga cabeceras ni asuntos. La caché vive en el proceso del panel y se
pierde al reiniciarlo; no se escribe nada en disco.
"""

from __future__ import annotations

import email.utils
import logging
import threading
import time
from concurrent.futures import Future, wait
from dataclasses import dataclass, field
from datetime import datetime, timezone

from roost.learn import is_learnable_label

log = logging.getLogger("roost.web")

CACHE_SECONDS = 300
# Lo más que una página del panel espera a Gmail. Pasado ese tiempo responde con un aviso y
# un botón "Reintentar"; la consulta sigue en segundo plano (cada operación IMAP tiene además
# su propio timeout de socket, ver IMAP_TIMEOUT) y, si termina, su resultado queda en caché.
DEADLINE_SECONDS = 30
IMAP_TIMEOUT = 20


def timeout_error(seconds: float) -> str:
    return f"Gmail no ha respondido en {seconds:g} segundos."

_clock = time.monotonic  # se sustituye en las pruebas


@dataclass
class LiveCounts:
    account: str
    fetched_at: datetime  # UTC
    total: int | None = None  # correos distintos con alguna etiqueta tuya; None si no se pudo contar
    by_label: list[tuple[str, int]] = field(default_factory=list)
    latest: dict[str, str] = field(default_factory=dict)  # etiqueta -> fecha (ISO, UTC) de su último correo
    error: str = ""
    timed_out: bool = False
    pending: bool = False  # aún consultándose (get con wait_for=False): la página lo pide luego aparte
    busy: str = ""  # cambios en marcha en esa cuenta (p. ej. «Aplicando regla…»): no se lee hasta que acaben


def in_background(fn, *args) -> Future:
    """Ejecuta `fn` en un hilo demonio: si la página deja de esperar, no bloquea nada."""
    fut: Future = Future()

    def run():
        try:
            fut.set_result(fn(*args))
        except BaseException as ex:  # noqa: BLE001 - se entrega a quien espera
            fut.set_exception(ex)

    threading.Thread(target=run, daemon=True).start()
    return fut


def _criteria(period: str, start: datetime | None, raw: str = "") -> tuple[str, ...]:
    """Criterios de búsqueda IMAP para el periodo. `raw`, búsqueda de Gmail adicional."""
    if period == "24h":  # SINCE solo admite días: Gmail sí entiende "últimas 24 h"
        return ("X-GM-RAW", f'"{(raw + " newer_than:1d").strip()}"')
    crit = ("SINCE", start.strftime("%d-%b-%Y")) if start else ()
    if raw:
        crit += ("X-GM-RAW", f'"{raw}"')
    return crit or ("ALL",)


def _iso(date_header: str) -> str:
    """Cabecera Date -> ISO en UTC ('' si no se entiende). Sirve para ordenar por «Más reciente»."""
    try:
        dt = email.utils.parsedate_to_datetime(date_header)
        dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds")
    except Exception:
        return ""


def count_account(g, period: str, start: datetime | None, latest: dict | None = None):
    """(total, [(etiqueta, correos)]). Si se pasa `latest`, apunta en él la fecha del último correo
    de cada etiqueta (una consulta pequeña más por etiqueta: solo la cabecera Date del último UID)."""
    rows = []
    crit = _criteria(period, start)
    for label in g.list_labels():
        if not is_learnable_label(label) or not g.select(label, readonly=True):
            continue
        uids = g.search(*crit)
        if uids:
            rows.append((label, len(uids)))
            if latest is not None:
                last = g.fetch(uids[-1:])
                latest[label] = _iso(last[0].date) if last else ""
    rows.sort(key=lambda r: (-r[1], r[0].lower()))
    total = None
    if g.select_all_mail():
        total = len(g.search(*_criteria(period, start, "has:userlabels")))
    return total, rows


def _key(account_id: str, period: str, latest: bool = False) -> tuple[str, str]:
    """Clave de la caché: las cifras con fechas (orden «Más reciente») van aparte de las normales."""
    return (account_id, period + ("+recientes" if latest else ""))


class LiveStats:
    def __init__(self, ttl: float = CACHE_SECONDS):
        self.ttl = ttl
        self._cache: dict[tuple[str, str], tuple[float, LiveCounts]] = {}
        self._inflight: dict[tuple[str, str], Future] = {}
        self._prefetching: set[str] = set()  # cuentas con una precarga en marcha
        self._lock = threading.Lock()

    def get(self, accounts, period: str, start: datetime | None, opener,
            deadline: float | None = None, latest: bool = False, wait_for: bool = True) -> list[LiveCounts]:
        """Un LiveCounts por cuenta, en el mismo orden. Solo consulta Gmail para lo que no está en caché.

        Espera como mucho `deadline` segundos (por defecto DEADLINE_SECONDS): las cuentas que no
        respondan a tiempo vuelven con `timed_out`. Si ya hay una consulta en curso para la misma
        cuenta y periodo (un "Reintentar"), se espera a esa en lugar de abrir otra conexión.

        `latest`: además, la fecha del último correo de cada etiqueta (orden «Más reciente»). Es una
        consulta más por etiqueta, así que va aparte en la caché y solo se pide con ese orden.

        `wait_for=False`: no espera nada. Lo que no está en caché se lanza en segundo plano y vuelve
        con `pending`; la página lo pide después cuenta a cuenta (y se une a esa misma consulta)."""
        deadline = DEADLINE_SECONDS if deadline is None else deadline
        found, pending = {}, {}
        now = _clock()
        with self._lock:
            for a in accounts:
                key = _key(a.id, period, latest)
                hit = self._cache.get(key)
                if hit and now - hit[0] < self.ttl:
                    found[a.id] = hit[1]
                elif key in self._inflight:
                    pending[a.id] = self._inflight[key]
                else:
                    pending[a.id] = self._inflight[key] = in_background(self._work, a, period, start, opener, latest)

        if pending and not wait_for:
            now_utc = datetime.now(timezone.utc)
            for aid, fut in pending.items():
                ok = fut.done() and not fut.exception()
                found[aid] = fut.result() if ok else LiveCounts(aid, now_utc, pending=True)
        elif pending:
            wait(pending.values(), timeout=deadline)
            for aid, fut in pending.items():
                found[aid] = (fut.result() if fut.done() else
                              LiveCounts(aid, datetime.now(timezone.utc), error=timeout_error(deadline), timed_out=True))
        return [found[a.id] for a in accounts]

    def prefetch(self, accounts, periods: dict, opener) -> list[threading.Thread]:
        """Precarga en segundo plano los periodos que no están en caché, para que al cambiar de
        filtro los datos salgan al momento. `periods`: {periodo: inicio}. Un hilo por cuenta que
        los consulta de uno en uno (no abre varias conexiones a la vez a la misma cuenta) y se
        salta los que ya estén en caché o en curso. Si esa cuenta ya tiene una precarga en marcha,
        no lanza otra. Devuelve los hilos lanzados (para las pruebas)."""
        threads = []
        for a in accounts:
            with self._lock:
                if a.id in self._prefetching:
                    continue
                self._prefetching.add(a.id)
            t = threading.Thread(target=self._prefetch_account, args=(a, dict(periods), opener), daemon=True)
            t.start()
            threads.append(t)
        return threads

    def _prefetch_account(self, a, periods: dict, opener) -> None:
        try:
            for period, start in periods.items():
                key = (a.id, period)
                with self._lock:
                    hit = self._cache.get(key)
                    if (hit and _clock() - hit[0] < self.ttl) or key in self._inflight:
                        continue
                    fut: Future = Future()
                    self._inflight[key] = fut  # una página que lo pida ahora espera a este
                try:
                    fut.set_result(self._work(a, period, start, opener))
                except BaseException as ex:  # noqa: BLE001 - _work ya registra sus errores
                    with self._lock:
                        self._inflight.pop(key, None)
                    fut.set_exception(ex)
        finally:
            with self._lock:
                self._prefetching.discard(a.id)

    def forget(self, account_id: str) -> None:
        """Olvida lo guardado de una cuenta (p. ej. tras clasificar a mano): la próxima carga lee Gmail."""
        with self._lock:
            for key in [k for k in self._cache if k[0] == account_id]:
                del self._cache[key]

    def _work(self, a, period: str, start: datetime | None, opener, latest: bool = False) -> LiveCounts:
        key = _key(a.id, period, latest)
        try:
            dates: dict[str, str] | None = {} if latest else None
            with opener(a) as g:
                total, rows = count_account(g, period, start, dates)
            lc = LiveCounts(a.id, datetime.now(timezone.utc), total, rows, dates or {})
        except Exception as ex:
            log.error("Estadísticas de %s: %s", a.id, ex)
            lc = LiveCounts(a.id, datetime.now(timezone.utc), error="No se pudo leer de Gmail.")
        # Antes de entregar el resultado: así la siguiente carga ya lo ve en caché (o reintenta).
        with self._lock:
            if not lc.error:  # los fallos no se guardan: se reintenta en la siguiente carga
                self._cache[key] = (_clock(), lc)
            self._inflight.pop(key, None)
        return lc
