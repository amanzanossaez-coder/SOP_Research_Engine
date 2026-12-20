"""Keep the last validated MSCI readings locally; this is not a history."""

import fcntl
import json
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile

from engine.us_dominance_monitor import MSCI_THRESHOLDS, valid_msci_weight


MSCI_CACHE = Path.home() / "Library/Application Support/SOP/ultima-ficha-msci.json"


def _read_cache(path, today):
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    readings = {}
    for index in MSCI_THRESHOLDS:
        try:
            row = payload[index]
            period = date.fromisoformat(row["date"])
            weight = row["weight"]
            if period <= today and valid_msci_weight(weight):
                readings[index] = (period, weight)
        except (KeyError, TypeError, ValueError):
            continue
    return readings


def _merge_readings(current, saved, today):
    verified, fallback = {}, set()
    for index in MSCI_THRESHOLDS:
        candidate, previous = current.get(index), saved.get(index)
        if (isinstance(candidate, tuple) and len(candidate) == 2
                and type(candidate[0]) is date and candidate[0] <= today
                and valid_msci_weight(candidate[1]) and (not previous or candidate[0] >= previous[0])):
            verified[index] = candidate
        elif previous:
            verified[index] = previous
            fallback.add(index)
    return verified, fallback


def resolve_msci_readings(current, today, path=None):
    path = MSCI_CACHE if path is None else path
    verified, fallback = _merge_readings(current, _read_cache(path, today), today)
    if not current:
        return verified, fallback
    pending = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            saved = _read_cache(path, today)
            verified, fallback = _merge_readings(current, saved, today)
            if verified != saved:
                serial = {key: {"date": day.isoformat(), "weight": weight}
                          for key, (day, weight) in verified.items()}
                with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
                    pending = Path(handle.name)
                    json.dump(serial, handle)
                pending.replace(path)
    except OSError:
        if pending is not None:
            pending.unlink(missing_ok=True)
    return verified, fallback
