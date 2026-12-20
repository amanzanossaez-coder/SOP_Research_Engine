"""Read FRED's public observation table when its CSV export is unavailable."""

import re
import subprocess
from datetime import date
from html.parser import HTMLParser
from math import isfinite


class _FredTable(HTMLParser):
    def __init__(self):
        super().__init__()
        self.metadata = {}
        self.rows = []
        self.extra = []
        self._observations = False
        self._in_extra = False
        self._row = None
        self._cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._observations = dict(attrs).get("id") == "data-table-observations"
        elif tag == "div" and dict(attrs).get("id") == "extra-rows":
            self._in_extra = True
        elif tag == "tr":
            self._row = []
        elif tag in ("th", "td") and self._row is not None:
            self._cell = []

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)
        if self._in_extra:
            self.extra.append(data)

    def handle_endtag(self, tag):
        if tag in ("th", "td") and self._cell is not None:
            self._row.append("".join(self._cell).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if len(self._row) == 2:
                key, value = self._row
                if self._observations and key != "DATE":
                    self.rows.append((key, value))
                elif not self._observations and key in ("Series ID", "Date Range"):
                    self.metadata[key] = value
            self._row = None
        elif tag == "table":
            self._observations = False
        elif tag == "div":
            self._in_extra = False


def parse_fred_table(html, series_id, today, *, sessions_only=False):
    table = _FredTable()
    table.feed(html)
    if table.metadata.get("Series ID") != series_id or not table.rows:
        return []
    for line in "".join(table.extra).splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"#(\d{4}-\d{2}-\d{2})\|\s*([\d.,]+)\s*", line.strip())
        if match is None:
            return []
        table.rows.append((match[1], match[2]))
    readings, days = [], []
    try:
        for raw_day, raw_value in table.rows:
            day = date.fromisoformat(raw_day)
            if day > today or (days and day <= days[-1]):
                return []
            days.append(day)
            if raw_value in ("", ".") or (sessions_only and day.weekday() >= 5):
                continue
            value = float(raw_value.replace(",", ""))
            if not isfinite(value) or value <= 0:
                return []
            readings.append((day, value))
    except ValueError:
        return []
    declared = table.metadata.get("Date Range")
    if declared and declared != f"{days[0]} to {days[-1]}":
        return []
    return readings


def load_fred_table(series_id, today, *, sessions_only=False):
    try:
        payload = subprocess.check_output(
            ["/usr/bin/curl", "-q", "--fail", "--silent", "--location", "--proto", "=https",
             "--max-time", "10", "--max-filesize", "5000000",
             f"https://fred.stlouisfed.org/data/{series_id}"], timeout=12,
        )
        return parse_fred_table(payload.decode("utf-8-sig"), series_id, today, sessions_only=sessions_only)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return []
