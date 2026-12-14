"""Recuento por etiqueta leído en vivo de Gmail, con caché en memoria.

El panel lo usa en la página de estadísticas: solo cuenta (UID SEARCH), no
descarga cabeceras ni asuntos. La caché vive en el proceso del panel y se
pierde al reiniciarlo; no se escribe nada en disco.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone

from roost.learn import is_learnable_label

log = logging.getLogger("roost.web")

CACHE_SECONDS = 300
_clock = time.monotonic  # se sustituye en las pruebas


@dataclass
class LiveCounts:
    account: str
    fetched_at: datetime  # UTC
    total: int | None = None  # correos distintos con alguna etiqueta tuya; None si no se pudo contar
    by_label: list[tuple[str, int]] = field(default_factory=list)
    error: str = ""


def _criteria(period: str, start: datetime | None, raw: str = "") -> tuple[str, ...]:
    """Criterios de búsqueda IMAP para el periodo. `raw`, búsqueda de Gmail adicional."""
    if period == "24h":  # SINCE solo admite días: Gmail sí entiende "últimas 24 h"
        return ("X-GM-RAW", f'"{(raw + " newer_than:1d").strip()}"')
    crit = ("SINCE", start.strftime("%d-%b-%Y")) if start else ()
    if raw:
        crit += ("X-GM-RAW", f'"{raw}"')
    return crit or ("ALL",)


def count_account(g, period: str, start: datetime | None) -> tuple[int | None, list[tuple[str, int]]]:
    rows = []
    crit = _criteria(period, start)
    for label in g.list_labels():
        if not is_learnable_label(label) or not g.select(label, readonly=True):
            continue
        n = len(g.search(*crit))
        if n:
            rows.append((label, n))
    rows.sort(key=lambda r: (-r[1], r[0].lower()))
    total = None
    if g.select_all_mail():
        total = len(g.search(*_criteria(period, start, "has:userlabels")))
    return total, rows


class LiveStats:
    def __init__(self, ttl: float = CACHE_SECONDS):
        self.ttl = ttl
        self._cache: dict[tuple[str, str], tuple[float, LiveCounts]] = {}
        self._lock = threading.Lock()

    def get(self, accounts, period: str, start: datetime | None, opener) -> list[LiveCounts]:
        """Un LiveCounts por cuenta, en el mismo orden. Solo consulta Gmail para lo que no está en caché."""
        found, missing = {}, []
        now = _clock()
        with self._lock:
            for a in accounts:
                hit = self._cache.get((a.id, period))
                if hit and now - hit[0] < self.ttl:
                    found[a.id] = hit[1]
                else:
                    missing.append(a)

        def work(a) -> LiveCounts:
            try:
                with opener(a) as g:
                    total, rows = count_account(g, period, start)
                return LiveCounts(a.id, datetime.now(timezone.utc), total, rows)
            except Exception as ex:
                log.error("Estadísticas de %s: %s", a.id, ex)
                return LiveCounts(a.id, datetime.now(timezone.utc), error="No se pudo leer de Gmail.")

        if missing:
            with ThreadPoolExecutor(max_workers=min(4, len(missing))) as pool:
                for lc in pool.map(work, missing):
                    found[lc.account] = lc
                    if not lc.error:  # los fallos no se guardan: se reintenta en la siguiente carga
                        with self._lock:
                            self._cache[(lc.account, period)] = (_clock(), lc)
        return [found[a.id] for a in accounts]
