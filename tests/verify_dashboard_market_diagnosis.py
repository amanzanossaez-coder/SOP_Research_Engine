#!/usr/bin/env python3
"""Verify that dashboard comparisons use the same trading dates."""

import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from generate_dashboard import (
    FRED_CREDIT_SERIES,
    diagnostic_sectors,
    load_credit_spreads,
    load_dashboard_bitcoin,
    load_dashboard_sp500,
    load_factset_reports,
    market_diagnosis,
    parse_factset_market_context,
)
from loaders.fred_table_loader import parse_fred_table


SOURCE = "https://advantage.factset.com/example.pdf"
COVER = """EARNINGS INSIGHT
December 18, 2026
Key Metrics
Earnings Growth: For Q4 2026, the estimated (year-over-year) earnings growth
rate for the S&P 500 is 29.1%.
Valuation: The forward 12-month P/E ratio for the S&P 500 is 16.9.
This P/E ratio is below the 5-year average (19.7) and below the 10-year average (19.1).
"""


def test_diagnostic_summary():
    close = date(2026, 12, 16)
    sessions = [close - timedelta(days=i) for i in reversed(range(45))]
    sessions = [day for day in sessions if day.weekday() < 5 and day != date(2026, 11, 26)][-21:]
    closes = dict.fromkeys(sessions, 7340.53)
    closes[close] = 6974.08
    provisional = close + timedelta(days=1)
    high, grade = FRED_CREDIT_SERIES
    spreads = {high: [(day, 3.47) for day in sessions[:-1]] + [(close, 3.89)],
               grade: [(day, 0.93) for day in sessions[:-1]] + [(close, 1.03)]}
    when = datetime(2026, 12, 20, 10, tzinfo=ZoneInfo("Europe/Madrid"))
    data = {
        "daily_sp500": {"latest": close, "closes": closes, "previous": sessions[-2],
                        "close": closes[close], "peak": 7840.0, "drawdown": closes[close] / 7840.0 - 1},
        "credit_spreads": spreads,
        "cboe_sp500": [(close, 6974.08), (provisional, 7196.60)],
        "sectors": {"start_20": sessions[0], "date": close,
                    "rows": [dict(label="Tecnología", move_20=-0.05, contribution=-0.02)]},
    }
    # A credit-only holiday must not move the start of the equity window.
    spreads[high] = sorted(spreads[high] + [(date(2026, 11, 26), 4.20)])
    html = market_diagnosis(data, when)
    summary = html.split('<div class="diagnostic-fact-list">', 1)[1].split('<div class="diagnostic-grid">', 1)[0]
    assert 'class="diagnostic-lead" id="lectura-mercado"' in html
    assert "Cierre FRED · 16/12/2026" in html and "+3,19%" not in summary
    assert summary.count('<article class="diagnostic-fact">') == 5
    labels = ("S&amp;P 500", "Sectores", "Beneficios estimados", "Valoración", "Prima de crédito")
    positions = [summary.index(label) for label in labels]
    assert positions == sorted(positions)
    assert summary.count("20 sesiones · 17/11–16/12") == 3
    assert all(text in summary for text in ("-4,99%", "+42 pb", "+10 pb"))
    assert all(text not in html for text in ("Lectura detallada", "Conclusión"))
    assert html.count('class="diagnostic-takeaway"') == 3
    assert html.count('data-window="5"') == html.count('data-window="20"') == 2
    assert 'data-chart-change-20="42"' in html and 'data-chart-change-20="10"' in html
    assert "Las 20 sesiones coinciden con el S&amp;P 500" in html
    spreads[grade].pop(2)
    unmatched = market_diagnosis(data, when)
    assert "Sin dato comparable" in unmatched
    assert "Ventanas propias del crédito" in unmatched


def test_factset():
    today = date(2026, 12, 20)
    context = parse_factset_market_context(COVER, today, SOURCE)
    assert context.index_growth == (4, 2026, 29.1)
    assert context.valuation == (date(2026, 12, 18), 16.9, 19.1)
    assert parse_factset_market_context(COVER, date(2026, 12, 17), SOURCE) is None
    with patch("generate_dashboard.fetch_factset_report", return_value=(b"pdf", SOURCE, COVER)), \
            patch("generate_dashboard.latest_factset_earnings", return_value=None), \
            patch("generate_dashboard.subprocess.run", side_effect=OSError):
        context, earnings, using_archive = load_factset_reports(today)
    assert context is not None and earnings is None and using_archive
    when = datetime(2026, 12, 20, tzinfo=ZoneInfo("Europe/Madrid"))
    html = market_diagnosis({"forward_valuation": context.valuation}, when)
    assert all(text in html for text in ("FactSet · 18/12", "16,9×", "19,1×"))


def test_sector_chart_summary():
    html = diagnostic_sectors({
        "date": date(2026, 12, 17),
        "rows": [
            {"label": name, "move_20": -0.02, "contribution": contribution}
            for name, contribution in (("Financieras", -0.004), ("Consumo", -0.002), ("Salud", -0.002))
        ],
    })
    assert html.count("75,0%") == 1
    assert "Financieras y Consumo concentran" in html
    assert "20 sesiones · 17/12/2026" in html and "Últimas 20 sesiones" not in html
    assert 'role="radiogroup"' in html and 'href="#sectores"' in html


def test_fred_recovery():
    html = """
    <table><tr><th>Series ID</th><td>SP500</td></tr>
      <tr><th>Date Range</th><td>2026-12-17 to 2026-12-19</td></tr></table>
    <table id="data-table-observations">
      <tr><th>DATE</th><th>VALUE</th></tr>
      <tr><th>2026-12-17</th><td>7196.60</td></tr></table>
    <div id="extra-rows">#2026-12-18| 7301.33
    #2026-12-19| 7300.00</div>
    """
    today = date(2026, 12, 20)
    closes = parse_fred_table(html, "SP500", today, sessions_only=True)
    assert closes == [(date(2026, 12, 17), 7196.6), (date(2026, 12, 18), 7301.33)]
    assert parse_fred_table(html, "CBBTCUSD", today) == []
    assert parse_fred_table(html.replace("7300.00", "bad"), "SP500", today) == []
    assert parse_fred_table(html.replace("2026-12-19|", "2026-12-18|"), "SP500", today) == []
    assert len(parse_fred_table(html, "SP500", today)) == 3
    assert parse_fred_table(html, "SP500", date(2026, 12, 18)) == []
    with patch("generate_dashboard.load_daily_sp500", return_value=None), \
            patch("generate_dashboard.load_indicator_series", return_value=[]), \
            patch("generate_dashboard.load_fred_table", return_value=closes) as table:
        assert load_dashboard_sp500(today)["close"] == 7301.33
        assert load_dashboard_bitcoin(today) == closes
        assert load_credit_spreads("BAMLH0A0HYM2", today) == closes
        assert [call.args[0] for call in table.call_args_list] == ["SP500", "CBBTCUSD", "BAMLH0A0HYM2"]


if __name__ == "__main__":
    test_diagnostic_summary()
    test_factset()
    test_sector_chart_summary()
    test_fred_recovery()
    print("DASHBOARD MARKET DIAGNOSIS : STABLE")
