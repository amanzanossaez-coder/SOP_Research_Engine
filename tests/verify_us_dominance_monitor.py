#!/usr/bin/env python3
"""Verify the documented MSCI bands and the dashboard's missing-data states."""

import sys
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine.us_dominance_monitor import evaluate_msci_weight
from generate_dashboard import msci_threshold_bar, render_html, thesis_section
from loaders.msci_snapshot_cache import resolve_msci_readings


def test_thresholds():
    cases = {
        "ACWI": [(49.99, "red"), (50, "amber"), (54.99, "amber"), (55, "normal"),
                 (70, "normal"), (70.01, "amber"), (75, "amber"), (75.01, "red")],
        "USA": [(30, "normal"), (30.01, "amber"), (35, "amber"), (35.01, "red")],
    }
    for index, values in cases.items():
        for weight, expected in values + [(None, "pending"), (float("nan"), "pending"), (101, "pending")]:
            assert evaluate_msci_weight(index, weight).level == expected, (index, weight)
    assert evaluate_msci_weight("ACWI", 48).direction == "below"
    assert evaluate_msci_weight("ACWI", 80).direction == "above"


def test_threshold_bar():
    acwi = msci_threshold_bar("ACWI", 64.66)
    usa = msci_threshold_bar("USA", 36.25)
    assert acwi.count('class="msci-band ') == 5
    assert '<span class="msci-band normal" style="width:15%"></span>' in acwi
    assert '<span class="msci-cut" style="--at:50%">50%</span>' in acwi
    assert '<span class="msci-cut" style="--at:75%">75%</span>' in acwi
    assert '<span class="msci-marker" style="--at:64.66%"></span>' in acwi
    assert '<span class="msci-cut" style="--at:35%">35%</span>' in usa
    assert '<span class="msci-marker" style="--at:36.25%"></span>' in usa
    assert "Sin observación disponible" in msci_threshold_bar("USA", None)
    assert "msci-marker" not in msci_threshold_bar("USA", float("nan"))


def test_snapshot_fallback():
    today = date(2026, 12, 15)
    november = date(2026, 11, 30)
    october = date(2026, 10, 30)
    initial = {"ACWI": (november, 64.66), "USA": (november, 36.25)}
    with TemporaryDirectory() as work:
        cache = Path(work) / "msci.json"
        assert resolve_msci_readings({}, today, cache) == ({}, set())
        assert resolve_msci_readings(initial, today, cache) == (initial, set())
        original = cache.read_bytes()
        assert resolve_msci_readings({"ACWI": (october, 50)}, today, cache) == (initial, {"ACWI", "USA"})
        assert cache.read_bytes() == original
        revised = {"ACWI": initial["ACWI"], "USA": (november, 34)}
        assert resolve_msci_readings({"USA": revised["USA"]}, today, cache) == (revised, {"ACWI"})
        assert resolve_msci_readings({}, today, cache) == (revised, {"ACWI", "USA"})


def test_dashboard():
    now = datetime(2026, 12, 15, 15, 0, tzinfo=ZoneInfo("Europe/Madrid"))
    missing = render_html({"shiller_available": False, "generated_at": now})
    for name in ("¿Crece?", "¿Sigue liderando?", "¿A qué precio?"):
        assert name in missing
    for section in ("tesis", "concentracion", "valoracion", "diagnostic-earnings", "patrimonio"):
        assert missing.count(f'id="{section}"') == 1, section
    assert 'href="#tesis"' in missing and 'data-signal="pending"' in missing
    assert "Consulta MSCI sin hora verificada" in missing
    assert 'class="msci-marker"' not in missing

    snapshot = SimpleNamespace(date=2026.12, context=SimpleNamespace(cape=38.0))
    report = SimpleNamespace(published=date(2026, 12, 11), baseline=date(2026, 9, 30),
                             quarter=4, rows=(("S&P 500", 4.0, 5.2),),
                             source="https://insight.factset.com/earningsinsight", page=7)
    data = {"snapshot": snapshot, "market_context": {"cape": (17.8, 1)},
            "factset_earnings": report, "forward_valuation": (report.published, 21.3, 18.5),
            "msci_acwi": (date(2026, 11, 30), 64.66), "msci_usa": (date(2026, 11, 30), 36.25),
            "msci_fallback": {"USA"}, "msci_checked_at": now}
    page = thesis_section(data, now, "")
    for expected in ('data-msci-index="acwi" data-signal="normal"',
                     'data-msci-index="usa" data-signal="red"', "Requiere revisión",
                     "1,25 pp por encima de 35%.",
                     "Último dato verificado · consulta pendiente", "30/11/2026",
                     "Consulta MSCI:", "5,2%", "+1,2 pp", "21,3×", "2026-12",
                     "Beneficio trimestral realizado: pendiente", "CAPE frente al resto del mundo: pendiente"):
        assert expected in page, expected


if __name__ == "__main__":
    test_thresholds()
    test_threshold_bar()
    test_snapshot_fallback()
    test_dashboard()
    print("US DOMINANCE MONITOR : STABLE")
