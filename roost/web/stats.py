"""Consultas de estadísticas sobre data/roost.db (sin red)."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

PERIODS = [("24h", "24 horas"), ("7d", "7 días"), ("30d", "30 días"),
           ("month", "Este mes"), ("year", "Este año"), ("all", "Todo")]
PERIOD_KEYS = {k for k, _ in PERIODS}


def period_start(period: str, tz: ZoneInfo, now: datetime | None = None) -> datetime | None:
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "24h":
        return now - timedelta(hours=24)
    if period == "7d":
        return midnight - timedelta(days=6)
    if period == "30d":
        return midnight - timedelta(days=29)
    if period == "month":
        return midnight.replace(day=1)
    if period == "year":
        return midnight.replace(month=1, day=1)
    return None


def bucket_format(period: str) -> str:
    return {"24h": "%Y-%m-%d %H:00", "year": "%Y-%m", "all": "%Y-%m"}.get(period, "%Y-%m-%d")


def query(db, period: str, tz: ZoneInfo, account: str = "", now: datetime | None = None) -> dict:
    start = period_start(period, tz, now)
    cond, params = [], []
    if start:
        cond.append("date >= ?")
        params.append(start.astimezone(timezone.utc).isoformat(timespec="seconds"))
    if account:
        cond.append("account = ?")
        params.append(account)
    where = (" WHERE " + " AND ".join(cond)) if cond else ""

    by_label = db.execute(
        f"SELECT account, label, COUNT(*), SUM(applied) FROM messages{where} "
        f"GROUP BY account, label ORDER BY account, COUNT(*) DESC, label", params).fetchall()

    fmt = bucket_format(period)
    series: dict[str, Counter] = defaultdict(Counter)
    for date, acc in db.execute(f"SELECT date, account FROM messages{where}", params):
        try:
            key = datetime.fromisoformat(date).astimezone(tz).strftime(fmt)
        except ValueError:
            continue
        series[key][acc] += 1

    by_account = Counter()
    for acc, _, n, _ in by_label:
        by_account[acc] += n
    return {
        "by_label": by_label,
        "by_account": by_account,
        "total": sum(by_account.values()),
        "series": sorted(series.items(), reverse=True),
        "simulated": sum(n - (a or 0) for _, _, n, a in by_label),
    }
