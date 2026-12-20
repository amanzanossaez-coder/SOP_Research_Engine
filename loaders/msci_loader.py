"""Read the tracked monthly weights directly from the official MSCI PDFs."""

import re
import subprocess
from datetime import date

from engine.us_dominance_monitor import valid_msci_weight


MSCI_ACWI_PDF = "https://www.msci.com/documents/10199/255599/msci-acwi-net.pdf"
MSCI_USA_PDF = "https://www.msci.com/documents/10199/255599/msci-usa-index-net.pdf"

_WEIGHTS_PAGE = """
import Foundation
import PDFKit
guard let document = PDFDocument(data: FileHandle.standardInput.readDataToEndOfFile()),
      let weightsPage = document.page(at: 1)?.string else { exit(1) }
print(weightsPage)
"""
_MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()


def parse_msci_weight(page: str, index: str, today: date) -> tuple[date, float] | None:
    dated = re.search(r"^([A-Z]{3}) (\d{1,2}), (\d{4})\b", page, re.MULTILINE)
    if not dated or f"MSCI {index} Index (" not in page:
        return None
    try:
        period = date(int(dated[3]), _MONTHS.index(dated[1]) + 1, int(dated[2]))
    except ValueError:
        return None
    if index == "ACWI":
        _, section, weights = page.partition("COUNTRY WEIGHTS")
        weight = re.search(r"\bUnited States\s+(\d+(?:\.\d+)?)%", weights) if section else None
    elif index == "USA":
        _, section, constituents = page.partition("TOP 10 CONSTITUENTS")
        weight = re.search(r"^Total\s+[\d,.]+\s+(\d+(?:\.\d+)?)\s*$",
                           constituents.split("FACTORS", 1)[0], re.MULTILINE) if section else None
    else:
        return None
    if weight and period <= today and valid_msci_weight(float(weight[1])):
        return period, float(weight[1])
    return None


def load_msci_weight(url: str, index: str, today: date) -> tuple[date, float] | None:
    try:
        pdf = subprocess.check_output(
            ["/usr/bin/curl", "-q", "--fail", "--silent", "--location", "--proto", "=https",
             "--max-time", "10", "--max-filesize", "5000000", url],
            timeout=12,
        )
        if not pdf.startswith(b"%PDF-"):
            return None
        page = subprocess.run(
            ["/usr/bin/swift", "-e", _WEIGHTS_PAGE],
            input=pdf, capture_output=True, check=True, timeout=15,
        ).stdout.decode("utf-8")
        return parse_msci_weight(page, index, today)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
