#!/usr/bin/env python3
"""Verify live dashboard synchronization on disposable workbook copies."""

import os
import sys
from contextlib import closing
from datetime import datetime, timedelta
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from generate_dashboard import daily_sp500_card, protocol_reading
from loaders.sp500_daily_loader import confirmed_sp500_drawdown
from serve_dashboard import HOST, DashboardHandler, refresh_capacity
from sync_aml_capacity import MADRID, sheet_paths


def make_target(path):
    ams_formulas = {
        "B16": "=SUM(B14:B15)", "B17": "=B16-B9", "B18": "=B16-B12",
        "B19": "=B16-B13", "B20": "=B17-B10", "B21": "=B17-B11",
        "B41": "=B15", "B44": "=B14", "B45": "=SUM(B40:B44)",
        **{f"B{line}": f"=B{line - 6}/B45" for line in range(46, 51)},
        **{f"G{line}": f"=$B${line + 33}" for line in range(7, 13)},
        **{f"H{line}": f"=$B${line + 39}" for line in range(7, 12)},
        **{f"G{line}": f"=$B${cell}" for line, cell in
           ((24, 14), (25, 15), (27, 16), (28, 9), (29, 17), (30, 12), (31, 13), (32, 18), (33, 19), (41, 60))},
    }
    boxes_formulas = {
        "C6": "=AMS!B41", "C7": "=AMS!B44", "C8": "=SUM(C6:C7)", "C9": "=AMS!B40",
        "C10": "=C9", "C11": "=AMS!B42", "C12": "=AMS!B43", "C13": "=SUM(C11:C12)",
        "C15": "=C8+C10+C13", "C16": "=C15-AMS!B45",
        **{f"D{line}": f"=C{line}/C$15" for line in (8, 10, 13)}, "D15": "=C15/C15",
        "Q3": "=$C$15", "X3": "=$D$8", "X4": "=$D$10", "X5": "=$D$13",
        "Q10": "=$C$8", "S10": "=$D$8", "Q14": "=$C$10", "S14": "=$D$10",
        "Q18": "=$C$13", "S18": "=$D$13",
    }
    payload = BytesIO()
    with closing(Workbook()) as book:
        book.active.title = "AMS"
        ams = book.active
        boxes = book.create_sheet("Cajas")
        for name in ("AML", "Proyecciones", "Notas"):
            book.create_sheet(name)
        for sheet, cell in ((ams, "C2"), (boxes, "C3"), (book["AML"], "C2"), (book["Notas"], "C2")):
            sheet[cell] = "Datos de prueba"
        book["Proyecciones"]["A1"] = "No modificar"
        fields = {
            14: "Liquidez actual — cuenta", 15: "Liquidez actual — Fondo Monetario",
            40: "SP500 (fondos indexados)", 42: "ETF", 43: "Pisos",
            60: "Minusvalía pendiente de compensar (TEF)",
        }
        for row, label in fields.items():
            ams[f"A{row}"] = label
            ams[f"B{row}"] = 0
        for row, amount in enumerate((5_000, 10_000, 20_000, 15_000, 25_000), 9):
            ams[f"B{row}"] = amount
        for sheet, formulas in ((ams, ams_formulas), (boxes, boxes_formulas)):
            for cell, formula in formulas.items():
                sheet[cell] = formula
        book.save(payload)
    with ZipFile(payload) as original, ZipFile(path, "w") as fixture:
        paths = sheet_paths(original)
        formula_sheets = {paths["AMS"], paths["Cajas"]}
        for entry in original.infolist():
            data = original.read(entry)
            if entry.filename in formula_sheets:
                # Excel supplies the cached results consumed by the sync.
                data = data.replace(b"<v />", b"<v>0</v>").replace(b"<v></v>", b"<v>0</v>")
            fixture.writestr(entry, data)


def test_refresh():
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        target = root / "facts.xlsx"
        make_target(target)
        ams = root / "ams.xlsx"
        day = datetime(2026, 12, 14).date()
        new_cash = 9_001
        assets = [50_000, 20_000, 12_000, 40_000, new_cash]
        total = sum(assets)
        with closing(Workbook()) as book:
            summary = book.active
            summary.title = "01. Resumen"
            summary["B3"] = datetime(day.year, day.month, day.day)
            for column, heading in enumerate(("TOTAL", "VALOR SP500", "VALOR FM", "VALOR ETFs", "PISOS", "LIQUIDEZ"), 1):
                summary.cell(6, column, heading)
            for column, balance in enumerate((total, *assets), 1):
                summary.cell(7, column, balance)
            summary["A20"] = "TEF MINUSVALÍA"
            summary["B20"] = -100
            book.save(ams)
        saved = datetime(day.year, day.month, day.day, 12, tzinfo=MADRID).timestamp()
        os.utime(ams, (saved, saved))

        with ZipFile(target) as book:
            paths = sheet_paths(book)
            untouched = {paths[name]: book.read(paths[name]) for name in ("AML", "Proyecciones")}
        warnings = refresh_capacity({"AMS": ams, "AML": root / "missing.xlsx"}, target, day)
        assert set(warnings) == {"AML"}, warnings
        with closing(load_workbook(target, read_only=True, data_only=True)) as book:
            assert book["AMS"]["B14"].value == new_cash
            assert abs(book["AMS"]["B45"].value - total) < 0.01
        with ZipFile(target) as book:
            assert all(book.read(part) == original for part, original in untouched.items())

        before = Path(target).read_bytes()
        assert not refresh_capacity({"AMS": ams}, target, day)
        assert Path(target).read_bytes() == before
        assert set(refresh_capacity({"AMS": ams}, target, day + timedelta(days=1))) == {"AMS"}
        assert Path(target).read_bytes() == before


def test_http():
    calls = []

    def page():
        calls.append(None)
        return str(len(calls)).encode()

    with ThreadingHTTPServer((HOST, 0), DashboardHandler) as server:
        server.dashboard = SimpleNamespace(page=page)
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            with closing(HTTPConnection(HOST, server.server_port, timeout=5)) as client:
                for expected in (b"1", b"2"):
                    client.request("GET", "/")
                    response = client.getresponse()
                    assert response.status == 200 and response.read() == expected
                    assert response.getheader("Cache-Control") == "no-store"
                for headers in ({"Host": "other.example"}, {"Sec-Fetch-Site": "cross-site"}):
                    client.request("GET", "/", headers=headers)
                    response = client.getresponse()
                    assert response.status == 403
                    response.read()
                client.request("GET", "/data/raw/personal_capacity_facts.xlsx")
                response = client.getresponse()
                assert response.status == 404
                response.read()
            assert len(calls) == 2
        finally:
            server.shutdown()
            thread.join()


def test_market_thresholds():
    now = datetime(2026, 12, 14, 22, 30, tzinfo=MADRID)
    latest = (now - timedelta(days=3)).date()
    previous = latest - timedelta(days=1)
    market = {
        "first": previous, "latest": latest, "close": 91.0, "previous": previous,
        "peak": 100.0, "peak_date": previous, "drawdown": -0.09, "change": -0.09,
        "closes": {previous: 100.0, latest: 91.0},
        "history": [(previous, 0.0, 0.0), (latest, -0.09, -0.09)],
    }
    assert confirmed_sp500_drawdown(market, now) is None
    monday = now.date()
    page = daily_sp500_card(market, now, [(latest, 91.0), (monday, 90.0)])
    assert "Alerta crítica · provisional" in page
    assert "Alerta crítica" not in daily_sp500_card(market, now, [(latest, 91.0), (monday, 90.01)])
    confirmed = {**market, "latest": monday, "drawdown": -0.15}
    assert confirmed_sp500_drawdown(confirmed, now) == -0.15

    profile = {
        "combined": SimpleNamespace(posture_ceiling="Deploy Partially"),
        "dry_powder": SimpleNamespace(status="authorized", authorized_amount=1200),
        "human_approval": None,
    }
    assert protocol_reading(profile, True)[2] == "reserve"
    profile["human_approval"] = SimpleNamespace(state="valid", blocked=False, effective_posture_ceiling="Conserve")
    assert protocol_reading(profile, True)[2] == "reserve"
    profile["human_approval"].effective_posture_ceiling = "Deploy Partially"
    assert protocol_reading(profile, True)[2] == "ready"


if __name__ == "__main__":
    test_refresh()
    test_http()
    test_market_thresholds()
    print("LIVE DASHBOARD : STABLE")
