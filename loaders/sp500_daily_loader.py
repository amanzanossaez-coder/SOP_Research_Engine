"""Confirmed S&P 500 closes shared by surveillance and first-tranche checks."""

import csv
import subprocess
from datetime import date, datetime, time, timedelta
from io import StringIO
from math import isfinite
from zoneinfo import ZoneInfo


FRED_SP500_SOURCE = "https://fred.stlouisfed.org/series/SP500"
FRED_SP500_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=SP500"
DAILY_SP500_CHART_SESSIONS = 20


def load_daily_sp500() -> dict | None:
    try:
        payload = subprocess.check_output(
            ["curl", "-q", "--fail", "--silent", "--location", "--proto", "=https",
             "--max-time", "10", FRED_SP500_CSV],
            timeout=12,
        )
        rows = csv.DictReader(StringIO(payload.decode("utf-8-sig")))
        if not {"observation_date", "SP500"}.issubset(rows.fieldnames or ()):
            return None

        closes = {}
        for row in rows:
            raw_value = row["SP500"]
            if raw_value in ("", "."):
                continue
            session = date.fromisoformat(row["observation_date"])
            close = float(raw_value)
            if session in closes or not isfinite(close) or close <= 0:
                return None
            closes[session] = close
    except (OSError, subprocess.SubprocessError, csv.Error, ValueError, TypeError):
        return None
    return sp500_market_from_closes(closes)


def sp500_market_from_closes(closes: dict[date, float]) -> dict | None:
    if not closes:
        return None

    sessions = sorted(closes)
    first, latest = sessions[0], sessions[-1]
    previous = sessions[-2] if len(sessions) > 1 else None
    span_days = (latest - first).days
    sufficient = (
        span_days >= 9 * 365
        and len(sessions) >= span_days * 0.6
        and all((right - left).days <= 7 for left, right in zip(sessions, sessions[1:]))
    )
    peak_date, peak = None, None
    previous_close = None
    history = []
    chart_start = len(sessions) - DAILY_SP500_CHART_SESSIONS
    for index, session in enumerate(sessions):
        close = closes[session]
        if sufficient and (peak is None or close >= peak):
            peak_date, peak = session, close
        if index >= chart_start:
            change = close / previous_close - 1 if previous_close is not None else None
            drawdown = close / peak - 1 if peak is not None else None
            history.append((session, change, drawdown))
        previous_close = close

    _, latest_change, latest_drawdown = history[-1]
    return {
        "first": first,
        "latest": latest,
        "close": closes[latest],
        "closes": closes,
        "previous": previous,
        "change": latest_change,
        "peak_date": peak_date,
        "peak": peak,
        "drawdown": latest_drawdown,
        "history": history,
    }


def sp500_reference_day(checked_at: datetime | None = None) -> date:
    new_york = ZoneInfo("America/New_York")
    checked_at = checked_at.astimezone(new_york) if checked_at is not None else datetime.now(new_york)
    reference_day = checked_at.date()
    if checked_at.time() < time(16):
        reference_day -= timedelta(days=1)
    while reference_day.weekday() >= 5:
        reference_day -= timedelta(days=1)
    return reference_day


def confirmed_sp500_drawdown(market: dict | None, checked_at: datetime | None = None) -> float | None:
    if market and market["latest"] == sp500_reference_day(checked_at):
        return market["drawdown"]
    return None
