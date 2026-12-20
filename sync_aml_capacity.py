import argparse
import math
import os
import posixpath
import re
import stat
from contextlib import ExitStack, closing
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from xml.etree import ElementTree
from xml.sax.saxutils import escape
from zipfile import ZipFile
from zoneinfo import ZoneInfo

from openpyxl import load_workbook


ROOT = Path(__file__).resolve().parent
SOURCE_FOLDER = ROOT.parent.parent / "0. AMS y AML"
SOURCES = {
    "AMS": SOURCE_FOLDER / "01. AMS. Cartera F. Indexados.xlsx",
    "AML": SOURCE_FOLDER / "02. AML. Cartera F. Indexados.xlsx",
}
TARGET = ROOT / "data/raw/personal_capacity_facts.xlsx"
SOURCE_SHEET = "01a. Resumen AML"
INPUTS = {
    "B13": ("C45", "Liquidez actual — cuenta"),
    "B14": ("D45", "Liquidez actual — Depósito Myinvestor (3,1% TAE)"),
    "B16": ("E45", "Liquidez actual — Fondo Monetario"),
    "B17": ("B45", "Liquidez total actual"),
    "B39": ("B7", "Fondos RV"),
    "B42": ("B27", "ETF (Aristócratas)"),
    "B52": ("C33", "Iberdrola"),
    "B53": ("E33", "BBVA"),
    "B54": ("D33", "TEF"),
    "B60": ("C17", "Papá"),
    "B61": ("D17", "Mamá"),
}
SOURCE_LABELS = {
    "B6": "FONDOS", "B16": "PLANES PENSIONES", "C16": "P. PENSIONES PAPÁ",
    "D16": "P. PENSIONES MAMÁ", "B26": "ETF", "D26": "ARISTÓCRATAS",
    "B32": "ACCIONES", "C32": "IBERDROLA", "D32": "TEF", "E32": "BBVA",
    "B44": "LIQUIDEZ + DEPÓSITOS", "C44": "LIQUIDEZ", "E44": "VALOR FM Axa",
}
MAIN_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL_ATTR = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
STAMP_LABEL = "Última sincronización"
STAMP_FORMAT = "%d/%m/%Y %H:%M"
STAMP_ROWS = {"Notas": 2, "AMS": 2, "AML": 2, "Cajas": 3, "Proyecciones": 3}
MADRID = ZoneInfo("Europe/Madrid")


def number(sheet, cell, *, allow_negative=False):
    value = sheet[cell].value
    if type(value) not in (int, float) or not math.isfinite(value) or (value < 0 and not allow_negative):
        raise ValueError(f"{sheet.title}!{cell}: importe guardado no válido")
    return value


def require_total(sheet, cell, expected):
    if not math.isclose(number(sheet, cell), expected, rel_tol=0, abs_tol=0.01):
        raise ValueError(f"{sheet.title}!{cell}: el total no cuadra con su desglose")


def add_formula(updates, sheet, cell, formula, value):
    if sheet[cell].value != formula:
        raise ValueError(f"{sheet.title}!{cell}: cambió la fórmula esperada")
    updates[cell] = value
    return value


def dated_summary(source, title, date_cell, today):
    summary = source.worksheets[0]
    if summary.title != title:
        raise ValueError(f"La primera pestaña del origen debe ser {title}")
    saved_date = summary[date_cell].value
    if isinstance(saved_date, datetime):
        saved_date = saved_date.date()
    if not isinstance(saved_date, date) or saved_date > today:
        raise ValueError(f"La fecha guardada de {title} no es válida")
    return summary, saved_date


def plan_aml(source, target, original, today):
    summary, saved_date = dated_summary(source, SOURCE_SHEET, "C3", today)
    for cell, label in SOURCE_LABELS.items():
        if str(summary[cell].value).strip() != label:
            raise ValueError(f"El encabezado de origen {cell} cambió")
    if not str(summary["D44"].value).startswith("DEPÓSITO 1 AÑO 3,1%"):
        raise ValueError("Cambió el depósito identificado en el resumen")

    aml, aml_saved = target["AML"], original["AML"]
    updates = {}
    for dest, (origin, label) in INPUTS.items():
        if aml[f"A{dest[1:]}"].value != label or aml[dest].data_type == "f":
            raise ValueError(f"AML!{dest}: cambió el campo de destino")
        updates[dest] = number(summary, origin)
    if (aml["A15"].value != "Liquidez actual — Depósito Pibank (2% TAE)"
            or number(aml_saved, "B15") != 0 or summary["F45"].value not in (None, 0)):
        raise ValueError("Hay un depósito adicional que requiere revisar la correspondencia")
    liquidity = updates["B17"]
    require_total(summary, "B45", sum(updates[cell] for cell in ("B13", "B14", "B16")))
    pensions = updates["B60"] + updates["B61"]
    stocks = sum(updates[cell] for cell in ("B52", "B53", "B54"))
    require_total(summary, "B17", pensions)
    require_total(summary, "B33", stocks)
    total = updates["B39"] + pensions + stocks + updates["B42"] + liquidity
    require_total(summary, "B3", total)
    if min(total, pensions, stocks) <= 0:
        raise ValueError("No se pueden verificar los porcentajes de cartera")

    reserve = number(aml_saved, "B8")
    dry_powder = liquidity - reserve
    floor_dry = number(aml_saved, "B9")
    ceiling_dry = number(aml_saved, "B10")
    for cell, formula, value in (
        ("B18", "=B17-B8", dry_powder),
        ("B19", "=B17-B11", liquidity - number(aml_saved, "B11")),
        ("B20", "=B17-B12", liquidity - number(aml_saved, "B12")),
        ("B21", "=B18-B9", dry_powder - floor_dry),
        ("B22", "=B18-B10", dry_powder - ceiling_dry),
        ("B40", "=B60+B61", pensions),
        ("B41", "=SUM(B52:B54)", stocks),
        ("B43", "=B17", liquidity),
        ("B44", "=SUM(B39:B43)", total),
        ("B77", "=B40", pensions),
    ):
        add_formula(updates, aml, cell, formula, value)
    for line, numerator in enumerate(range(39, 44), 45):
        cell = f"B{numerator}"
        add_formula(updates, aml, f"B{line}", f"={cell}/B44", updates[cell] / total)
    for line, numerator in enumerate(range(52, 55), 55):
        cell = f"B{numerator}"
        add_formula(updates, aml, f"B{line}", f"={cell}/B41", updates[cell] / stocks)
    for line, numerator in enumerate(range(60, 62), 62):
        cell = f"B{numerator}"
        add_formula(updates, aml, f"B{line}", f"={cell}/B40", updates[cell] / pensions)

    # Keep the linked summary block's cached values in step with the source
    # cells. openpyxl preserves formulas but does not calculate their cached
    # results, and downstream readers use those cached results.
    for cell, formula, value in (
        ("G7", "=$B$39", updates["B39"]), ("H7", "=$B$45", updates["B45"]),
        ("G8", "=$B$40", updates["B40"]), ("H8", "=$B$46", updates["B46"]),
        ("G9", "=$B$41", updates["B41"]), ("H9", "=$B$47", updates["B47"]),
        ("G10", "=$B$42", updates["B42"]), ("H10", "=$B$48", updates["B48"]),
        ("G11", "=$B$43", updates["B43"]), ("H11", "=$B$49", updates["B49"]),
        ("G12", "=$B$44", updates["B44"]),
        ("G24", "=$B$13", updates["B13"]), ("G25", "=$B$16", updates["B16"]),
        ("G26", "=$B$14", updates["B14"]), ("G27", "=$B$17", updates["B17"]),
        ("G28", "=$B$8", number(aml_saved, "B8")), ("G29", "=$B$18", updates["B18"]),
        ("G30", "=$B$11", number(aml_saved, "B11")), ("G31", "=$B$12", number(aml_saved, "B12")),
        ("G32", "=$B$19", updates["B19"]), ("G33", "=$B$20", updates["B20"]),
        ("G41", "=$B$78", number(aml_saved, "B78", allow_negative=True)),
    ):
        add_formula(updates, aml, cell, formula, value)

    boxes = target["Cajas"]
    box_updates = {}
    growth = updates["B39"] + pensions
    risk = stocks + updates["B42"]
    box_total = liquidity + growth + risk
    for cell, formula, value in (
        ("C21", "=AML!B43", liquidity), ("C22", "=C21", liquidity),
        ("C23", "=AML!B39", updates["B39"]), ("C24", "=AML!B40", pensions),
        ("C25", "=SUM(C23:C24)", growth), ("C26", "=AML!B41", stocks),
        ("C27", "=AML!B42", updates["B42"]), ("C28", "=SUM(C26:C27)", risk),
        ("C30", "=C22+C25+C28", box_total), ("C31", "=C30-AML!B44", box_total - total),
        ("D22", "=C22/C$30", liquidity / box_total),
        ("D25", "=C25/C$30", growth / box_total),
        ("D28", "=C28/C$30", risk / box_total), ("D30", "=C30/C30", 1),
    ):
        add_formula(box_updates, boxes, cell, formula, value)
    for cell, formula, value in (
        ("Q27", "=$C$30", box_total), ("Y3", "=$D$22", liquidity / box_total),
        ("Y4", "=$D$25", growth / box_total), ("Y5", "=$D$28", risk / box_total),
        ("Q34", "=$C$22", liquidity), ("S34", "=$D$22", liquidity / box_total),
        ("Q38", "=$C$25", growth), ("S38", "=$D$25", growth / box_total),
        ("Q42", "=$C$28", risk), ("S42", "=$D$28", risk / box_total),
        ("S22", "=ROUND($C$16,2)", 0.0), ("S46", "=ROUND($C$31,2)", 0.0),
    ):
        add_formula(box_updates, boxes, cell, formula, value)
    return saved_date, {"AML": updates, "Cajas": box_updates}


def plan_ams(source, target, original, today):
    summary, saved_date = dated_summary(source, "01. Resumen", "B3", today)
    for cell, label in (
        ("A6", "TOTAL"), ("B6", "VALOR SP500"), ("C6", "VALOR FM"),
        ("D6", "VALOR ETFs"), ("E6", "PISOS"), ("F6", "LIQUIDEZ"),
    ):
        if str(summary[cell].value).strip() != label:
            raise ValueError(f"El encabezado AMS de origen {cell} cambió")
    if "TEF MINUSVALÍA" not in str(summary["A20"].value):
        raise ValueError("Cambió el concepto fiscal identificado en el resumen AMS")

    ams, ams_saved = target["AMS"], original["AMS"]
    updates = {}
    for dest, origin, label in (
        ("B14", "F7", "Liquidez actual — cuenta"),
        ("B15", "C7", "Liquidez actual — Fondo Monetario"),
        ("B40", "B7", "SP500 (fondos indexados)"),
        ("B42", "D7", "ETF"),
        ("B43", "E7", "Pisos"),
        ("B60", "B20", "Minusvalía pendiente de compensar (TEF)"),
    ):
        if ams[f"A{dest[1:]}"].value != label or ams[dest].data_type == "f":
            raise ValueError(f"AMS!{dest}: cambió el campo de destino")
        updates[dest] = number(summary, origin, allow_negative=dest == "B60")
    if updates["B60"] > 0:
        raise ValueError("La minusvalía de AMS debe ser negativa o cero")

    liquidity = updates["B14"] + updates["B15"]
    total = sum(updates[cell] for cell in ("B14", "B15", "B40", "B42", "B43"))
    require_total(summary, "A7", total)
    if total <= 0:
        raise ValueError("No se pueden verificar los porcentajes de cartera AMS")

    dry_powder = liquidity - number(ams_saved, "B9")
    for cell, formula, value in (
        ("B16", "=SUM(B14:B15)", liquidity), ("B17", "=B16-B9", dry_powder),
        ("B18", "=B16-B12", liquidity - number(ams_saved, "B12")),
        ("B19", "=B16-B13", liquidity - number(ams_saved, "B13")),
        ("B20", "=B17-B10", dry_powder - number(ams_saved, "B10")),
        ("B21", "=B17-B11", dry_powder - number(ams_saved, "B11")),
        ("B41", "=B15", updates["B15"]), ("B44", "=B14", updates["B14"]),
        ("B45", "=SUM(B40:B44)", total),
    ):
        add_formula(updates, ams, cell, formula, value)
    for line, numerator in enumerate(range(40, 45), 46):
        cell = f"B{numerator}"
        add_formula(updates, ams, f"B{line}", f"={cell}/B45", updates[cell] / total)

    # Same cache refresh for the linked summary block on the AMS sheet.
    for cell, formula, value in (
        ("G7", "=$B$40", updates["B40"]), ("H7", "=$B$46", updates["B46"]),
        ("G8", "=$B$41", updates["B41"]), ("H8", "=$B$47", updates["B47"]),
        ("G9", "=$B$42", updates["B42"]), ("H9", "=$B$48", updates["B48"]),
        ("G10", "=$B$43", updates["B43"]), ("H10", "=$B$49", updates["B49"]),
        ("G11", "=$B$44", updates["B44"]), ("H11", "=$B$50", updates["B50"]),
        ("G12", "=$B$45", updates["B45"]),
        ("G24", "=$B$14", updates["B14"]), ("G25", "=$B$15", updates["B15"]),
        ("G27", "=$B$16", updates["B16"]), ("G28", "=$B$9", number(ams_saved, "B9")),
        ("G29", "=$B$17", updates["B17"]), ("G30", "=$B$12", number(ams_saved, "B12")),
        ("G31", "=$B$13", number(ams_saved, "B13")), ("G32", "=$B$18", updates["B18"]),
        ("G33", "=$B$19", updates["B19"]), ("G41", "=$B$60", updates["B60"]),
    ):
        add_formula(updates, ams, cell, formula, value)

    boxes = target["Cajas"]
    box_updates = {}
    growth = updates["B40"]
    rest = updates["B42"] + updates["B43"]
    box_total = liquidity + growth + rest
    for cell, formula, value in (
        ("C6", "=AMS!B41", updates["B41"]), ("C7", "=AMS!B44", updates["B44"]),
        ("C8", "=SUM(C6:C7)", liquidity), ("C9", "=AMS!B40", growth),
        ("C10", "=C9", growth), ("C11", "=AMS!B42", updates["B42"]),
        ("C12", "=AMS!B43", updates["B43"]), ("C13", "=SUM(C11:C12)", rest),
        ("C15", "=C8+C10+C13", box_total), ("C16", "=C15-AMS!B45", box_total - total),
        ("D8", "=C8/C$15", liquidity / box_total),
        ("D10", "=C10/C$15", growth / box_total),
        ("D13", "=C13/C$15", rest / box_total), ("D15", "=C15/C15", 1),
    ):
        add_formula(box_updates, boxes, cell, formula, value)
    for cell, formula, value in (
        ("Q3", "=$C$15", box_total), ("X3", "=$D$8", liquidity / box_total),
        ("X4", "=$D$10", growth / box_total), ("X5", "=$D$13", rest / box_total),
        ("Q10", "=$C$8", liquidity), ("S10", "=$D$8", liquidity / box_total),
        ("Q14", "=$C$10", growth), ("S14", "=$D$10", growth / box_total),
        ("Q18", "=$C$13", rest), ("S18", "=$D$13", rest / box_total),
    ):
        add_formula(box_updates, boxes, cell, formula, value)
    return saved_date, {"AMS": updates, "Cajas": box_updates}


def sheet_paths(archive):
    workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
    relations = ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    paths = {rel.attrib["Id"]: rel.attrib["Target"] for rel in relations}
    return {
        sheet.attrib["name"]: posixpath.normpath(posixpath.join("xl", paths[sheet.attrib[REL_ATTR]])).lstrip("/")
        for sheet in workbook.find(f"{MAIN_NS}sheets")
    }


def replace_values(payload, changes):
    xml = payload.decode("utf-8")
    for cell, value in changes.items():
        pattern = rf'(<c\b(?=[^>]*\br="{cell}")[^>]*>(?:<f\b[^>]*>[^<]*</f>)?<v>)[^<]*(</v></c>)'
        xml, count = re.subn(pattern, lambda match: f"{match[1]}{value:.16g}{match[2]}", xml)
        if count != 1:
            raise ValueError(f"{cell}: no se encontró exactamente una celda numérica modificable")
    return xml.encode("utf-8")


def stamp_sheet(payload, row, timestamp, style):
    xml = payload.decode("utf-8")
    cells = "".join(
        f'<c r="{column}{row}" s="{style}" t="inlineStr"><is><t>{escape(text)}</t></is></c>'
        for column, text in (("A", STAMP_LABEL), ("B", timestamp))
    )
    row_pattern = rf'(<row\b(?=[^>]*\br="{row}")[^>]*>)(.*?)(</row>)'

    def replace_row(match):
        body = re.sub(
            rf'<c\b(?=[^>]*\br="[AB]{row}")(?:[^>]*/>|[^>]*>.*?</c>)',
            "", match[2], flags=re.DOTALL,
        )
        return match[1] + cells + body + match[3]

    xml, count = re.subn(row_pattern, replace_row, xml, flags=re.DOTALL)
    if not count:
        following_row = rf'(?=<row\b(?=[^>]*\br="{row + 1}")[^>]*>)'
        xml, count = re.subn(following_row, f'<row r="{row}">{cells}</row>', xml)
    if count != 1:
        raise ValueError(f"No se encontró una posición única para la marca de la fila {row}")
    return xml.encode("utf-8")


def update(source_paths, target_path, *, apply=False, required_date=None, stamp_unchanged=True, stamp_sheets=None):
    lock = target_path.with_name(f"~${target_path.name}")
    if lock.exists():
        raise ValueError("Cierra el Excel de destino antes de actualizarlo")
    source_stats = {name: path.stat().st_mtime_ns for name, path in source_paths.items()}
    source_bytes = {name: path.read_bytes() for name, path in source_paths.items()}
    target_bytes = target_path.read_bytes()
    today = datetime.now(MADRID).date()
    stamp_rows = STAMP_ROWS if stamp_sheets is None else {name: STAMP_ROWS[name] for name in stamp_sheets}
    dates, plan = {}, {}
    planners = {"AMS": plan_ams, "AML": plan_aml}
    with ExitStack() as stack:
        target = stack.enter_context(closing(load_workbook(BytesIO(target_bytes), read_only=True)))
        original = stack.enter_context(closing(load_workbook(BytesIO(target_bytes), read_only=True, data_only=True)))
        for name, payload in source_bytes.items():
            source = stack.enter_context(closing(load_workbook(BytesIO(payload), read_only=True, data_only=True)))
            dates[name], updates = planners[name](source, target, original, today)
            if required_date is not None:
                saved = datetime.fromtimestamp(source_stats[name] / 1e9, MADRID).date()
                if dates[name] != required_date or saved != required_date:
                    raise ValueError(f"El Excel de {name} no consta guardado con datos del {required_date:%d/%m/%Y}.")
            for sheet, cells in updates.items():
                plan.setdefault(sheet, {}).update(cells)
        changes = {
            sheet: {cell: value for cell, value in cells.items()
                    if not math.isclose(float(original[sheet][cell].value), value, abs_tol=1e-8, rel_tol=1e-14)}
            for sheet, cells in plan.items()
        }
        timestamp = datetime.now(MADRID).strftime(STAMP_FORMAT)
        stamps = {}
        for name, row in stamp_rows.items():
            label, previous = (target[name][f"{column}{row}"].value for column in ("A", "B"))
            if (label, previous) != (None, None):
                try:
                    if label != STAMP_LABEL:
                        raise ValueError
                    datetime.strptime(previous, STAMP_FORMAT)
                except (TypeError, ValueError) as error:
                    raise ValueError(f"{name}!A{row}:B{row}: la zona de sincronización está ocupada") from error
            if (label, previous) != (STAMP_LABEL, timestamp):
                stamps[name] = row
    origin_dates = ", ".join(f"{name} {saved_date:%d/%m/%Y}" for name, saved_date in dates.items())
    values_changed = any(changes.values())
    status = "Patrimonios actualizados" if values_changed else "Patrimonios al día"
    if not values_changed and (not stamp_unchanged or not stamps):
        return f"{status} · fechas guardadas: {origin_dates}."
    if not apply:
        return (f"Patrimonios validados · {origin_dates} · "
                f"{sum(map(len, changes.values()))} valores y resultados de fórmulas por actualizar. "
                "La marca de sincronización se actualiza al aplicar.")

    with ZipFile(BytesIO(target_bytes)) as archive:
        paths = sheet_paths(archive)
        replacements = {paths[sheet]: replace_values(archive.read(paths[sheet]), cells)
                        for sheet, cells in changes.items() if cells}
        if stamps:
            ams = ElementTree.fromstring(archive.read(paths["AMS"]))
            reference = ams.find(f".//{MAIN_NS}c[@r='C5']")
            style = reference.get("s", "0") if reference is not None else "0"
            for name, row in stamps.items():
                part = paths[name]
                payload = replacements.get(part, archive.read(part))
                replacements[part] = stamp_sheet(payload, row, timestamp, style)
        output = BytesIO()
        with ZipFile(output, "w") as updated:
            for item in archive.infolist():
                updated.writestr(item, replacements[item.filename] if item.filename in replacements else archive.read(item))
    result = output.getvalue()
    with closing(load_workbook(BytesIO(result), read_only=True, data_only=True)) as verification:
        for sheet, cells in plan.items():
            for cell, value in cells.items():
                if not math.isclose(verification[sheet][cell].value, value, abs_tol=1e-8, rel_tol=1e-14):
                    raise ValueError(f"{sheet}!{cell}: no pasó la comprobación de lectura")
        for name, row in stamp_rows.items():
            if (verification[name][f"A{row}"].value, verification[name][f"B{row}"].value) != (STAMP_LABEL, timestamp):
                raise ValueError(f"{name}: no se pudo verificar la marca de sincronización")
    pending = None
    try:
        with NamedTemporaryFile(dir=target_path.parent, suffix=".xlsx", delete=False) as handle:
            pending = Path(handle.name)
            handle.write(result)
        os.chmod(pending, stat.S_IMODE(target_path.stat().st_mode))
        if (lock.exists() or target_path.read_bytes() != target_bytes
                or any(path.stat().st_mtime_ns != source_stats[name]
                       or path.read_bytes() != source_bytes[name] for name, path in source_paths.items())):
            raise ValueError("Uno de los libros cambió durante la lectura; se conserva el destino")
        os.replace(pending, target_path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
    return f"{status} · fechas guardadas: {origin_dates}. Última sincronización: {timestamp} (Madrid)."


def main():
    parser = argparse.ArgumentParser(description="Sincroniza AMS y AML desde sus resúmenes de cartera guardados.")
    parser.add_argument("--apply", action="store_true", help="Escribe el destino si supera las comprobaciones.")
    args = parser.parse_args()
    try:
        print(update(SOURCES, TARGET, apply=args.apply))
    except Exception as error:
        parser.exit(1, f"Patrimonios no actualizados: {error}\n")


if __name__ == "__main__":
    main()
