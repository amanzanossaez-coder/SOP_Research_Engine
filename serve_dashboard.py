"""Serve the SOP dashboard privately, checking saved portfolios on every reload."""

import logging
import os
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock
from time import monotonic

import generate_dashboard as dashboard
from sync_aml_capacity import MADRID, ROOT, SOURCES, TARGET, update


HOST = "127.0.0.1"
PORT = 8765
MARKET_CACHE_SECONDS = 900
SP500_WATCH_CACHE_SECONDS = 60


def refresh_capacity(sources, target, today):
    warnings = {}
    for name, path in sources.items():
        try:
            update(
                {name: path}, target, apply=True, required_date=today,
                stamp_unchanged=False, stamp_sheets=("Notas", name, "Cajas"),
            )
        except Exception as error:
            logging.warning("%s: %s", name, error)
            warnings[name] = (
                f"No se pudo verificar y sincronizar el Excel del {today:%d/%m/%Y}. "
                "Se muestra el último saldo registrado, sin evaluación vigente."
            )
    return warnings


class LiveDashboard:
    def __init__(self):
        self.lock = Lock()
        self.market = {}
        self.market_expires = 0
        self.watch_expires = 0

    def page(self):
        with self.lock:
            if monotonic() >= self.market_expires:
                self.market = dashboard.load_dashboard_market_data()
                self.market_expires = monotonic() + MARKET_CACHE_SECONDS
                self.watch_expires = monotonic() + SP500_WATCH_CACHE_SECONDS
            elif monotonic() >= self.watch_expires:
                self.market.update(dashboard.load_sp500_watch_data())
                self.watch_expires = monotonic() + SP500_WATCH_CACHE_SECONDS

            today = datetime.now(MADRID).date()
            warnings = refresh_capacity(SOURCES, TARGET, today)
            drawdown = dashboard.confirmed_sp500_drawdown(self.market.get("daily_sp500"))
            data = dashboard.build_dashboard_data(confirmed_daily_drawdown=drawdown)
            if data.get("personal_capacity_available"):
                dates = dashboard.capacity_source_dates(today)
                # Do not present today's date as verified after a failed sync.
                data["capacity_source_dates"] = {
                    name: day for name, day in dates.items() if name not in warnings or day < today
                }
            data.update(self.market, capacity_refresh_warnings=warnings)
            return dashboard.render_html(data).encode("utf-8")


class DashboardHandler(BaseHTTPRequestHandler):
    def respond(self, status, content, content_type="text/plain; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        try:
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        host = f"{HOST}:{self.server.server_port}"
        if (self.headers.get("Host") != host
                or self.headers.get("Origin") not in (None, f"http://{host}")
                or self.headers.get("Sec-Fetch-Site") == "cross-site"):
            self.respond(403, b"Acceso solo desde el panel local.")
            return
        path = self.path.partition("?")[0]
        if path == "/health":
            self.respond(200, b"SOP dashboard")
        elif path == "/favicon.ico":
            self.respond(204, b"")
        elif path != "/":
            self.respond(404, b"Ruta no disponible.")
        else:
            try:
                page = self.server.dashboard.page()
            except Exception:
                logging.exception("No se pudo generar el panel del SOP")
                self.respond(503, "No se pudo generar el panel. Vuelve a cargar la página.".encode())
                return
            self.respond(200, page, "text/html; charset=utf-8")


def main():
    os.chdir(ROOT)
    with ThreadingHTTPServer((HOST, PORT), DashboardHandler) as server:
        server.dashboard = LiveDashboard()
        print(f"Panel SOP: http://{HOST}:{PORT}/#patrimonio", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
