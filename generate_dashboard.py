"""
SOP -- Panel de Estado
RE-DASH.1.4 -- Static SOP/Shiller Audit Dashboard, "lectura rápida" pass

Generates a single static HTML file (outputs/dashboard.html) that
makes the current state of the Research Engine and the SOP gates/
protocols visible, without changing anything about how they work.

Read-only, single command, no server:

    python3 generate_dashboard.py

RE-DASH.1.4 (2026-08-15) is a full design pass agreed with Armando
BEFORE writing any code (see conversation the same day) -- explicitly
"no dispares todavía en ejecutar, vamos a centrarnos antes en dejarlo
bien perfilado". Confirmed points, all implemented here:

-   "Estado hoy": a colored dot (semáforo) next to the dominant action
    text -- color supports, text leads, never the other way round.
-   "Por qué no se actúa": one line per variable (label + short pill
    value), not prose sentences. No notes -- if the reader wants more,
    the relevant block below already has it.
-   "Estado por patrimonio": two separate compact tables (Armando's
    explicit choice, option B over one wide table) -- one for
    liquidity (cifra real + suelo + techo + estado), one for
    postura/Human Approval/Dry Powder. Keeps money and permissions
    visually separate.
-   "Datos de mercado": each figure gets a one-line historical context
    computed from real data -- z-score against the FULL Shiller series
    (1871-2026, Armando's explicit choice over a shorter window, for
    traceability), banded at |z|<0.5 "cerca de", <1.5 "por encima/por
    debajo", >=1.5 "muy por encima/por debajo" (thresholds Armando
    confirmed). Drawdown is reported as a plain fact, not a z-score --
    "en máximo histórico" or "caída del X% desde máximo" reads more
    honestly than comparing a mostly-zero series to its own mean.
-   "Evidencia histórica": reworded once more, folding "horizonte" and
    "fondo del episodio" into one plain intro sentence instead of a
    separate technical row, answering both questions Armando asked
    ("¿fondo es el punto de máximo drawdown?" -- sí; "¿qué es el
    retorno mediano?" -- el valor típico de los 5 años siguientes) in
    the sentence itself, not as an aside.
-   Title/subtitle: "SOP -- Panel de Estado" / "Lectura de mercado,
    evidencia y autorización patrimonial. Solo lectura."

One feature discussed and explicitly DROPPED, not built: "Qué haría
falta para cambiar el estado". Verified by direct execution before
deciding, not assumed: Evidence Quality Gate's ceiling is structurally
capped at `Prepare` today (`not measurable` -> `Prepare`; if it were
ever `validated` it would map to `Conserve`, an even MORE restrictive
ceiling -- RE-037.1's own design, "no less-restrictive Evidence
Quality state is authorized"). And `Prepare` authorizes exactly the
same 0% Dry Powder deployment as `Conserve`
(`DryPowderProtocol.TRANCHE_PARAMETERS` only defines tranches for
`Deploy Partially`/`Deploy Aggressively`) -- confirmed by running
`DryPowderProtocol().evaluate()` directly with `current_posture=Prepare`
before this decision, not assumed. A "path from Conserve to Prepare"
feature would therefore describe a transition with zero practical
consequence, add no information beyond what "Por qué no se actúa"
already states (just grammatically inverted), and push the dashboard's
tone from "objective mirror" toward "roadmap to action" -- exactly what
this project has resisted everywhere else (no simuladores, no
proyecciones, no falsa sensación de progreso). Armando's own closing
question ("¿de verdad necesitamos esto?") is answered here: no.

Kept unchanged from earlier iterations, still correct: never fuses
AMS/AML into one number when they disagree (RE-043.1); predictive
validity is never framed as a cause of today's `Conserve` ceiling;
real liquidity floor AND ceiling from `personal_capacity_facts.xlsx`
(RE-DASH.1.3 correction); Detalle técnico stays the only place raw
English state names and code identifiers appear; Spanish
decimal/thousands number formatting throughout the main view.
"""

import csv
import html
import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from io import BytesIO, StringIO
from math import ceil, floor, isclose, isfinite, log10
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
from zipfile import BadZipFile

from openpyxl import load_workbook
from pandas import to_numeric
from sync_aml_capacity import SOURCES as CAPACITY_SOURCES, plan_aml, plan_ams

from engine.date_utils import year_month
from engine.drawdown_engine import run_drawdown_engine
from engine.dry_powder_ledger_state import (
    build_local_dry_powder_ledger_state,
    to_dry_powder_protocol_inputs,
)
from engine.dry_powder_protocol import (
    FIRST_TRANCHE_DRAWDOWN,
    FIRST_TRANCHE_THRESHOLD_NOT_MET,
    DryPowderProtocol,
)
from engine.evidence_quality_gate import (
    EvidenceQualityGate,
    GlobalModelValidationState,
    PREDICTIVE_VALIDATION_NOT_DEMONSTRATED,
    build_local_evidence_quality_inputs,
)
from engine.gate_combination import POSTURE_ORDER
from engine.human_approval import VALID, HumanApprovalGate
from engine.human_approval_state import build_local_human_approval_inputs
from engine.live_episode import run_live_episode_detector
from engine.personal_capacity_facts_gate import (
    REQUIRED_LABELS,
    PersonalCapacityFactsGate,
    build_local_personal_capacity_facts_inputs,
)
from engine.posture_mapper import evaluate_capital_posture
from engine.regime_comparability_gate import (
    RegimeComparabilityGate,
    build_local_regime_comparability_inputs,
)
from engine.research_engine import ResearchEngine
from engine.us_dominance_monitor import MSCI_THRESHOLDS, evaluate_msci_weight, valid_msci_weight
from loaders.fred_table_loader import load_fred_table
from loaders.msci_loader import MSCI_ACWI_PDF, MSCI_USA_PDF, load_msci_weight
from loaders.msci_snapshot_cache import resolve_msci_readings
from loaders.personal_capacity_facts_loader import load_personal_capacity_facts_raw
from loaders.sp500_daily_loader import (
    DAILY_SP500_CHART_SESSIONS,
    FRED_SP500_SOURCE,
    confirmed_sp500_drawdown,
    load_daily_sp500,
    sp500_market_from_closes,
    sp500_reference_day,
)


OUTPUT_PATH = Path("outputs/dashboard.html")
CAPACITY_FACTS_PATH = Path("data/raw/personal_capacity_facts.xlsx")
CAPACITY_DATES_CACHE = Path.home() / "Library/Application Support/SOP/fechas-patrimonio-panel.json"
CBOE_SP500_CSV = "https://cdn.cboe.com/api/global/us_indices/daily_prices/SPX_History.csv"
FRED_CREDIT_SERIES = {
    "BAMLH0A0HYM2": "Bonos de mayor riesgo crediticio",
    "BAMLC0A0CM": "Bonos de menor riesgo crediticio",
}
ECB_EUR_USD_SERIES = "EXR.D.USD.EUR.SP00.A"
ECB_EUR_USD_SOURCE = "https://data.ecb.europa.eu/data/datasets/EXR/EXR.D.USD.EUR.SP00.A"
ECB_EUR_USD_CSV = (
    "https://data-api.ecb.europa.eu/service/data/EXR/D.USD.EUR.SP00.A"
    "?format=csvdata"
)
ECB_EUR_USD_CHART_OBSERVATIONS = 20
FACTSET_EARNINGS_INSIGHT = "https://insight.factset.com/earningsinsight"
FACTSET_ARCHIVE = (
    "https://advantage.factset.com/hubfs/Website/Resources%20Section/Research%20Desk/"
    "Earnings%20Insight/EarningsInsight_"
)
FACTSET_MONTHLY_CACHE = Path.home() / "Library/Caches/SOP/factset-monthly.json"
FACTSET_EARNINGS_ARCHIVE = Path.home() / "Library/Application Support/SOP/factset-earnings"
FACTSET_FIRST_PAGE = """
import Foundation
import PDFKit
guard let document = PDFDocument(data: FileHandle.standardInput.readDataToEndOfFile()),
      let firstPage = document.page(at: 0)?.string else { exit(1) }
print(firstPage)
"""
DAILY_SP500_REVIEW = -0.075
DAILY_SP500_PRIORITY = -0.10
PE_REFERENCE_MONTHS = 120
PE_CHART_MONTHS = 12
SHILLER_PATH = Path("data/raw/shiller.xlsx")

# RE-DASH.1.3 -- real column in data/raw/personal_capacity_facts.xlsx, not
# in REQUIRED_LABELS because no gate scores it (display-only figure).
LIQUIDITY_CEILING_LABEL = "Techo de liquidez total (máximo óptimo)"

# RE-DASH.1.5 -- the workbook already computes these two gaps itself
# (formulas, not this script) -- reused as-is rather than recomputed, same
# principle as the floor/ceiling above: one audited source of truth, not a
# second calculation that could drift from it.
LIQUIDITY_GAP_FLOOR_LABEL = "Exceso/(Déficit) vs. suelo de liquidez"
LIQUIDITY_GAP_CEILING_LABEL = "Exceso/(Déficit) vs. techo de liquidez"

# RE-DASH.1.4 -- thresholds for "Datos de mercado"'s historical-context
# column, confirmed by Armando: objective z-score bands, not a judgment
# call per figure.
Z_THRESHOLD_NEAR = 0.5
Z_THRESHOLD_NOTABLE = 1.5

# RE-DASH.1.5 -- second historical reference window for Datos de mercado,
# alongside the full series -- Armando's request: "quizás de los últimos
# 50 años", both shown side by side.
RECENT_WINDOW_YEARS = 50

# ---------------------------------------------------------------------------
# Translation layer
# ---------------------------------------------------------------------------

POSTURE_ES = {
    "Conserve": "Conservar",
    "Prepare": "Preparar",
    "Deploy Partially": "Desplegar Parcialmente",
    "Deploy Aggressively": "Desplegar Agresivamente",
    "Blocked": "Bloqueado",
}

POSTURE_COLOR = {
    "Conserve": "warn",
    "Prepare": "warn",
    "Deploy Partially": "ok",
    "Deploy Aggressively": "ok",
    "Blocked": "bad",
}

GATE_STATE_ES = {
    "conservative": "Sin límite adicional",
    "not measurable": "No medible",
    "comparable": "Comparable",
    "not comparable": "No comparable",
}

# Short, label-friendly dimension names (distinct from REGIME_DIMENSION_ES
# below, which is grammatically fitted for mid-sentence use).
REGIME_DIMENSION_LABEL_ES = {
    "cape": "CAPE",
    "inflation": "Inflación",
    "interest_rate": "Tipo de interés",
}

REGIME_DIMENSION_ES = {
    "cape": "CAPE",
    "inflation": "la inflación",
    "interest_rate": "el tipo de interés",
}

# Short compact verdict, for one-line rows (Por qué no se actúa).
FACT_FIELD_SHORT_ES = {
    "liquidity_adequate": "Por debajo del suelo",
    "near_term_cash_needs_covered": "Sin cubrir",
    "fixed_obligations_manageable": "Sin cubrir",
    "debt_service_manageable": "No manejable",
    "income_concentration_acceptable": "Concentración alta",
    "portfolio_concentration_acceptable": "Concentración alta",
    "emergency_reserve_adequate": "Por debajo del mínimo",
    "time_horizon_constraints_covered": "Evento próximo sin cubrir",
    "fiscal_operational_constraints_manageable": "Restricción pendiente",
}

FACT_FIELD_LABEL_ES = {
    "liquidity_adequate": "liquidez",
    "near_term_cash_needs_covered": "necesidades de caja a corto plazo",
    "fixed_obligations_manageable": "obligaciones fijas",
    "debt_service_manageable": "servicio de deuda",
    "income_concentration_acceptable": "concentración de ingresos",
    "portfolio_concentration_acceptable": "concentración de cartera",
    "emergency_reserve_adequate": "colchón de emergencia",
    "time_horizon_constraints_covered": "horizonte / eventos de liquidez",
    "fiscal_operational_constraints_manageable": "restricciones fiscales/operativas",
}


# ---------------------------------------------------------------------------
# Formatting -- Spanish decimal/thousands convention throughout the main
# view (comma decimal, period thousands): "10,2%", "172.330,77 €".
# ---------------------------------------------------------------------------


def _es_decimal(formatted: str) -> str:
    return formatted.replace(".", ",")


def _fmt_pct(value, decimals=1):
    if value is None:
        return "No disponible"
    return _es_decimal(f"{value * 100:.{decimals}f}%")


def _fmt_rate(value, decimals=2):
    """
    `Rate GS10` is already a percentage-point figure (4.44 means 4.44%),
    confirmed by reading Snapshot.context.interest_rate directly. Never
    multiplies by 100 like `_fmt_pct` does for the fraction-typed fields
    (drawdown, inflation).
    """
    if value is None:
        return "No disponible"
    return _es_decimal(f"{value:.{decimals}f}%")


def _fmt_num(value, decimals=1):
    if value is None:
        return "No disponible"
    return _es_decimal(f"{value:.{decimals}f}")


def _fmt_shiller_date(value):
    if value is None:
        return "No disponible"
    year, month = year_month(value)
    return f"{year}-{month:02d}"


def _fmt_amount(value):
    """Full Spanish thousands+decimal convention: 172330.77 -> "172.330,77"."""
    if value is None:
        return "No disponible"
    formatted = f"{value:,.2f}"
    return formatted.replace(",", "\x00").replace(".", ",").replace("\x00", ".")


def _esc(value) -> str:
    return html.escape(str(value))


# ---------------------------------------------------------------------------
# Data collection
# ---------------------------------------------------------------------------


def build_dashboard_data(*, confirmed_daily_drawdown=None) -> dict:
    """
    Collects every result this dashboard shows, using exactly the same
    calls audit_posture.py already makes end-to-end, plus two read-only
    additions: real liquidity figures from
    load_personal_capacity_facts_raw() (RE-DASH.1.2/.3), and historical
    mean/std for CAPE/inflación/tipos over the full Shiller series
    (RE-DASH.1.4), both computed from data already loaded for the
    pipeline -- no new data source, no gate logic touched.
    """

    dataset = run_drawdown_engine()

    if dataset is None:
        return {"shiller_available": False}

    research = ResearchEngine().run(dataset)
    snapshot = research.snapshot
    evidence = research.evidence

    current_episode = run_live_episode_detector()

    eq_local = build_local_evidence_quality_inputs(evidence)
    eq_result = EvidenceQualityGate().evaluate(
        local=eq_local,
        global_state=GlobalModelValidationState(
            predictive_validation_status=PREDICTIVE_VALIDATION_NOT_DEMONSTRATED,
        ),
    )

    regime_local = build_local_regime_comparability_inputs(snapshot, evidence)
    regime_result = RegimeComparabilityGate().evaluate(regime_local)

    # Market-wide ceiling only (Evidence Quality + Regime Comparability).
    # Deliberately NOT a per-patrimonio fusion.
    market_ceiling = evaluate_capital_posture(eq_result, regime_result)

    # RE-DASH.1.4 -- historical reference for "Datos de mercado", full
    # Shiller series (1871-2026, Armando's explicit choice). .mean()/.std()
    # skip NaN by default -- early rows with unpopulated columns are
    # excluded from the reference the same way pandas always handles this,
    # not a special case introduced here.
    market_context = {
        "cape": (dataset.data["CAPE"].mean(), dataset.data["CAPE"].std()),
        "inflation": (
            dataset.data["InflationRate1Y"].mean(),
            dataset.data["InflationRate1Y"].std(),
        ),
        "interest_rate": (
            dataset.data["Rate GS10"].mean(),
            dataset.data["Rate GS10"].std(),
        ),
    }

    # RE-DASH.1.5 -- second reference window, Armando's request: full
    # history AND a more recent 50-year slice, side by side, not one
    # replacing the other. RECENT_WINDOW_YEARS subtracted directly from the
    # latest Shiller AAAA.MM float date -- same integer-year-offset pattern
    # drawdown_engine.py already uses (e.g. peak_date - 3 for the 3-year
    # pre-crash window), not a new date-arithmetic convention.
    earliest_date = dataset.data["Date"].min()
    latest_date = dataset.data["Date"].max()
    recent_cutoff = latest_date - RECENT_WINDOW_YEARS
    recent_df = dataset.data[dataset.data["Date"] >= recent_cutoff]
    market_context_recent = {
        "cape": (recent_df["CAPE"].mean(), recent_df["CAPE"].std()),
        "inflation": (
            recent_df["InflationRate1Y"].mean(),
            recent_df["InflationRate1Y"].std(),
        ),
        "interest_rate": (
            recent_df["Rate GS10"].mean(),
            recent_df["Rate GS10"].std(),
        ),
    }

    personal_capacity_inputs = build_local_personal_capacity_facts_inputs()
    liquidity_raw = load_personal_capacity_facts_raw()
    breakdowns = load_patrimonio_breakdown(liquidity_raw) if liquidity_raw else {}
    human_approval_inputs = build_local_human_approval_inputs()
    ledger_states = build_local_dry_powder_ledger_state()

    patrimonios = {}

    if personal_capacity_inputs is not None:

        pc_gate = PersonalCapacityFactsGate()
        ha_gate = HumanApprovalGate()

        for patrimonio_name, pc_local in personal_capacity_inputs.items():

            pc_result = pc_gate.evaluate(pc_local)

            combined = evaluate_capital_posture(
                eq_result, regime_result, pc_result
            )

            ha_inputs = (
                human_approval_inputs.get(patrimonio_name)
                if human_approval_inputs is not None
                else None
            )

            ha_result = None
            ha_missing_reason = None

            if human_approval_inputs is None:
                ha_missing_reason = "data/raw/human_approval_attestations.xlsx not found"
            elif ha_inputs is None:
                ha_missing_reason = "no attestation recorded for this patrimonio"
            else:
                ha_result = ha_gate.evaluate(ha_inputs)

            ledger_state = (
                ledger_states.get(patrimonio_name)
                if ledger_states is not None
                else None
            )

            dp_result = None
            dp_note = None

            if ledger_states is None:
                dp_note = "data/raw/dry_powder_ledger.xlsx not found"
            elif ledger_state is None:
                dp_note = "no ledger tab found for this patrimonio"
            else:
                human_approval_above_ceiling = (
                    ha_result.authorizes_dry_powder_ceiling_90
                    if ha_result is not None
                    else False
                )

                dp_inputs = to_dry_powder_protocol_inputs(
                    ledger_state,
                    combined.posture_ceiling,
                    human_approval_above_ceiling=human_approval_above_ceiling,
                    confirmed_daily_drawdown=confirmed_daily_drawdown,
                )

                if dp_inputs is None:
                    dp_note = "; ".join(ledger_state.explanations) or "not evaluated"
                else:
                    dp_result = DryPowderProtocol().evaluate(dp_inputs)

            concepto_map = (
                liquidity_raw.get(patrimonio_name, {}) if liquidity_raw is not None else {}
            )
            liquidity_actual = concepto_map.get(REQUIRED_LABELS["liquidez_total"])
            liquidity_floor = concepto_map.get(REQUIRED_LABELS["suelo_total_liquidez"])
            liquidity_ceiling = concepto_map.get(LIQUIDITY_CEILING_LABEL)
            liquidity_gap_floor = concepto_map.get(LIQUIDITY_GAP_FLOOR_LABEL)
            liquidity_gap_ceiling = concepto_map.get(LIQUIDITY_GAP_CEILING_LABEL)

            patrimonios[patrimonio_name] = {
                "personal_capacity": pc_result,
                "combined": combined,
                "human_approval": ha_result,
                "human_approval_missing_reason": ha_missing_reason,
                "dry_powder": dp_result,
                "dry_powder_note": dp_note,
                "breakdown": breakdowns.get(patrimonio_name),
                "annual_income": concepto_map.get("Ingresos recurrentes anuales"),
                "annual_expenses": concepto_map.get("Gasto anual estimado"),
                "liquidity_actual": liquidity_actual,
                "liquidity_floor": liquidity_floor,
                "liquidity_ceiling": liquidity_ceiling,
                "liquidity_gap_floor": liquidity_gap_floor,
                "liquidity_gap_ceiling": liquidity_gap_ceiling,
            }

    return {
        "shiller_available": True,
        "generated_at": datetime.now(),
        "snapshot": snapshot,
        "current_episode": current_episode,
        "evidence": evidence,
        "eq_result": eq_result,
        "regime_result": regime_result,
        "market_ceiling": market_ceiling,
        "market_context": market_context,
        "market_context_recent": market_context_recent,
        "market_monthly": dataset.data[["Date", "CAPE", "InflationRate1Y", "Rate GS10"]].tail(12),
        "shiller_valuation": dataset.data.reindex(columns=["Date", "P", "E"]),
        "cape_price_date": shiller_cape_price_date(snapshot.date),
        "recent_window_start": recent_cutoff,
        "market_full_start": earliest_date,
        "market_latest_date": latest_date,
        "personal_capacity_available": personal_capacity_inputs is not None,
        "patrimonios": patrimonios,
        "predictive_validation_status": PREDICTIVE_VALIDATION_NOT_DEMONSTRATED,
    }


# ---------------------------------------------------------------------------
# Historical context (Datos de mercado)
# ---------------------------------------------------------------------------


def _zscore(value, mean, std):
    if value is None or mean is None or std is None or std == 0:
        return None
    return (value - mean) / std


def _context_words(z: float) -> tuple:
    """
    Single source of truth for the z-score threshold bands, thresholds
    confirmed by Armando: |z|<0.5 "cerca de", <1.5 "por encima/debajo",
    >=1.5 "muy por encima/debajo". Returns (short, long) so
    context_band()'s full sentence and the KPI cards' compact labels
    share one set of thresholds instead of two copies that could drift.
    """

    if abs(z) < Z_THRESHOLD_NEAR:
        return "Cerca de la media", "Cerca de su media histórica"
    if abs(z) < Z_THRESHOLD_NOTABLE:
        if z > 0:
            return "Por encima", "Por encima de su media histórica"
        return "Por debajo", "Por debajo de su media histórica"
    if z > 0:
        return "Muy por encima", "Muy por encima de su media histórica"
    return "Muy por debajo", "Muy por debajo de su media histórica"


def context_band(value, mean, std) -> str:
    """
    Objective z-score band against the full historical Shiller series,
    as a full sentence. Never claims regime comparability -- that is
    Regime Comparability Gate's job, over the matched-episode sample, a
    different and narrower reference population. This is a wider,
    purely descriptive comparison.
    """

    z = _zscore(value, mean, std)
    if z is None:
        return "Sin referencia histórica suficiente"
    return _context_words(z)[1]


def shiller_cape_price_date(period: float) -> date | None:
    year, month = year_month(period)
    if year is None or month is None:
        return None

    note_pattern = re.compile(
        r"([a-z]+)\s+price\s+is\s+([a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?\s+close\b",
        re.IGNORECASE,
    )
    workbook = None
    try:
        workbook = load_workbook(SHILLER_PATH, read_only=True, data_only=True)
        seen_period = False
        rows = workbook["Data"].iter_rows(min_row=9, max_col=2, values_only=True)
        for observed, price_note in rows:
            if isinstance(observed, (int, float)):
                seen_period = observed == period
            if not seen_period or not isinstance(price_note, str):
                continue
            match = note_pattern.search(price_note)
            if match:
                note_month = datetime.strptime(match[1][:3].title(), "%b").month
                price_month = datetime.strptime(match[2][:3].title(), "%b").month
                if note_month == month:
                    return date(year - (price_month > month), price_month, int(match[3]))
    except (OSError, KeyError, ValueError, BadZipFile):
        return None
    finally:
        if workbook is not None:
            workbook.close()
    return None


def kpi_benchmark(value, label, mean, formatter) -> str:
    has_value = value is not None and isfinite(value) and value > 0
    has_mean = mean is not None and isfinite(mean) and mean > 0
    current_text = formatter(value) if has_value else "Sin dato"
    mean_text = formatter(mean) if has_mean else "Sin dato"
    return f"""
    <dl class="kpi-benchmark">
      <div class="kpi-benchmark-latest">
        <dt>Último dato</dt>
        <dd class="shiller-value">{_esc(current_text)}</dd>
      </div>
      <div class="kpi-benchmark-reference">
        <dt>{_esc(label)}</dt>
        <dd class="shiller-value">{_esc(mean_text)}</dd>
      </div>
    </dl>
    <h4 class="kpi-timeline-label">Evolución mensual</h4>
    """


def market_kpi(title, value, formatter, dates, values, references=(), *, format_date=_fmt_shiller_date, color_by_sign=False, subtitle="", footer="", benchmark=None, plot_points=False, provisional_date=None, value_suffix="", chart_heading="") -> str:
    observations = [
        (day, reading if reading is not None and isfinite(reading) else None)
        for day, reading in zip(dates, values)
    ]
    valid = [reading for _, reading in observations if reading is not None]
    chart = '<p class="shiller-caption">Sin datos para el gráfico</p>'
    if valid:
        if plot_points:
            low, high = min(valid), max(valid)
            padding = max((high - low) * 0.1, 0.00005)
            low, high = low - padding, high + padding
        else:
            low, high = min(0, *valid), max(0, *valid)
        spread = (high - low) or 1
        baseline = "" if plot_points else f'<span class="shiller-baseline" style="top:{high / spread:.2%}"></span>'
        bars = []
        for index, (day, reading) in enumerate(observations):
            date_label = format_date(day)
            reading_label = "Sin dato" if reading is None else formatter(reading)
            marked_date = f"{date_label}*" if day == provisional_date else date_label
            bar = ""
            if reading is not None:
                current = " shiller-current" if index == len(observations) - 1 else ""
                if plot_points:
                    bar = f'<span class="kpi-point{current}" style="top:{(high - reading) / spread:.2%}"></span>'
                else:
                    height = abs(reading) / spread * 100
                    start = (high - max(0, reading)) / spread * 100
                    zero = " shiller-zero" if reading == 0 else ""
                    bar = f'<span class="shiller-bar{current}{zero}" style="top:{start:.2f}%;height:{height:.2f}%"></span>'
            provenance = " · Cboe, pendiente de actualizar con FRED" if day == provisional_date else ""
            label = _esc(f"{date_label} · {reading_label}{provenance}")
            bars.append(
                '<label class="shiller-slot">'
                f'<input type="radio" name="{_esc(title)}" aria-label="{label}">'
                f'<span class="shiller-plot" aria-hidden="true">{bar}</span>'
                f'<span class="shiller-readout" aria-hidden="true">{_esc(marked_date)} <strong>{_esc(reading_label)}</strong></span>'
                '</label>'
            )
        start_label = _esc(format_date(observations[0][0]))
        end_day = observations[-1][0]
        end_label = _esc(format_date(end_day)) + ("*" if end_day == provisional_date else "")
        chart = f"""
        <div class="shiller-chart" role="radiogroup" aria-label="Valores de {_esc(title)}">
          {baseline}{''.join(bars)}
        </div>
        <div class="shiller-dates"><span>{start_label}</span><span>{end_label}</span></div>
        """

    comparison = []
    for label, mean in references:
        mean_label = formatter(mean) if mean is not None and isfinite(mean) else "Sin dato"
        comparison.append(f'<div><dt>{_esc(label)}</dt><dd>{_esc(mean_label)}</dd></div>')
    relative = f'<dl class="shiller-references">{"".join(comparison)}</dl>' if comparison else ""
    available = value is not None and isfinite(value)
    formatted = formatter(value) if available else "Sin dato"
    classes = "shiller-kpi"
    if color_by_sign and available and value != 0:
        classes += " kpi-negative" if value < 0 else " kpi-positive"
    subtitle_html = f'<p class="shiller-caption kpi-subtitle">{_esc(subtitle)}</p>' if subtitle else ""
    marker = '<sup class="sp500-provisional-marker" aria-label="Dato provisional de Cboe">*</sup>' if provisional_date else ""
    value_html = (
        kpi_benchmark(value, *benchmark, formatter)
        if benchmark is not None else f'<div class="shiller-value">{_esc(formatted)}{marker}</div>'
    )
    if value_suffix:
        value_html = f'<div class="kpi-value-row">{value_html}{value_suffix}</div>'
    if chart_heading:
        return f"""
        <article class="{classes} watch-quote">
          <div class="watch-quote-overview"><h3>{_esc(title)}</h3>{value_html}{subtitle_html}</div>
          <div class="watch-quote-chart"><h4>{_esc(chart_heading)}</h4>{chart}</div>
          <footer class="watch-card-footer">{footer}</footer>
        </article>"""
    return f"""
    <article class="{classes}">
      <h3>{_esc(title)}</h3>
      {subtitle_html}
      {value_html}
      {chart}
      {relative}
      {footer}
    </article>
    """


# ---------------------------------------------------------------------------
# Por qué no se actúa -- compact rows
# ---------------------------------------------------------------------------


def _regime_direction(dim: str, snapshot_ctx, match_contexts) -> str | None:
    """
    Direction of today's value relative to the matched episodes' range
    for one regime dimension. Reuses exactly the values
    RegimeComparabilityGate._dimension_covered() already compares
    (snapshot.context.<dim> vs [episode.context.<dim> for the same
    evidence.matches]) -- not a second, independently-computed source
    of truth. Returns "alto"/"bajo" only when today's value falls
    strictly outside the matched range on that side; None if not
    determinable (missing value today, or no match provides this
    dimension) -- never guessed.
    """
    today_value = getattr(snapshot_ctx, dim, None)
    values = [v for v in (getattr(ctx, dim, None) for ctx in match_contexts) if v is not None]
    if today_value is None or not values:
        return None
    if today_value > max(values):
        return "alto"
    if today_value < min(values):
        return "bajo"
    return None


def build_porque_rows(data: dict) -> dict:
    """
    One row per variable: {"label", "value", "color"}. No prose. Never
    fuses AMS/AML: if their combined postures differ, returns
    `mixed=True` with a row set per patrimonio instead of one shared
    list (RE-043.1).
    """

    episode = data["current_episode"]
    regime = data["regime_result"]

    shared_rows = [
        {
            "label": "Episodio mensual (Shiller)",
            "value": (
                f"Activo desde {_fmt_shiller_date(episode.peak_date)} ({episode.duration_months} meses)"
                if episode is not None else "Sin episodio activo"
            ),
            "color": "warn" if episode is not None else "neutral",
        }
    ]

    if regime.state == "not comparable":
        snapshot_ctx = data["snapshot"].context
        match_contexts = [
            match.episode.context
            for match in data["evidence"].matches
            if match.episode.context is not None
        ]
        for e in regime.explanations:
            for dim, label in REGIME_DIMENSION_LABEL_ES.items():
                if not e.startswith(f"{dim}:"):
                    continue
                direction = _regime_direction(dim, snapshot_ctx, match_contexts)
                if direction == "alto":
                    value = "Muy alto frente al histórico comparable"
                elif direction == "bajo":
                    value = "Muy bajo frente al histórico comparable"
                else:
                    # Fail-closed: direction not determinable from the
                    # real match data (missing values on either side) --
                    # do not guess "alto"/"bajo" without verifying it.
                    value = "Fuera del rango que tuvieron los episodios parecidos"
                shared_rows.append(
                    {"label": f"Régimen ({label})", "value": value, "color": "bad"}
                )
                break
    elif regime.state == "comparable":
        shared_rows.append(
            {
                "label": "Régimen",
                "value": "Dentro del rango que tuvieron los episodios parecidos",
                "color": "ok",
            }
        )
    else:
        shared_rows.append(
            {"label": "Régimen", "value": "Sin datos suficientes para comparar", "color": "warn"}
        )

    predictive_value = (
        "No demostrada"
        if data["predictive_validation_status"] == PREDICTIVE_VALIDATION_NOT_DEMONSTRATED
        else str(data["predictive_validation_status"])
    )
    shared_rows.append({"label": "Validez predictiva", "value": predictive_value, "color": "warn"})

    if not data["personal_capacity_available"]:
        shared_rows.append({"label": "Patrimonios", "value": "No disponible", "color": "neutral"})
        return {"mixed": False, "rows": shared_rows}

    warnings = data.get("capacity_refresh_warnings", {})
    profiles = {name: p for name, p in data["patrimonios"].items() if name not in warnings}
    for name in warnings:
        shared_rows.append({"label": name, "value": "Datos sin actualizar", "color": "warn"})
    postures = {name: p["combined"].posture_ceiling for name, p in profiles.items()}

    if len(set(postures.values())) > 1:
        per_patrimonio = {}
        for name, p in profiles.items():
            rows = list(shared_rows)
            pc = p["personal_capacity"]
            for f in pc.failed_fields:
                rows.append({
                    "label": f"{name} — {FACT_FIELD_LABEL_ES.get(f, f).capitalize()}",
                    "value": FACT_FIELD_SHORT_ES.get(f, "Limitado"),
                    "color": "bad",
                })
            per_patrimonio[name] = {"posture": postures[name], "rows": rows}
        return {"mixed": True, "per_patrimonio": per_patrimonio}

    rows = list(shared_rows)
    for name, p in profiles.items():
        pc = p["personal_capacity"]
        for f in pc.failed_fields:
            rows.append({
                "label": f"{name} — {FACT_FIELD_LABEL_ES.get(f, f).capitalize()}",
                "value": FACT_FIELD_SHORT_ES.get(f, "Limitado"),
                "color": "bad",
            })

    posture = next(iter(postures.values()), None)
    return {"mixed": False, "posture": posture, "rows": rows}


def drawdown_context(drawdown) -> str:
    """
    RE-SHILLER-DASH.1 -- extracted from render_html()'s inline block
    (was duplicated logic waiting to happen: generate_shiller_dashboard.py
    needs the exact same "plain fact, not z-score" drawdown reading
    RE-DASH.1.4 already established -- a market mostly at 0% drawdown
    would read as "cerca de la media" under z-score banding, which
    misrepresents "at an all-time high" as some middling reading. One
    function, both dashboards import it, so the two can't drift.
    """
    if drawdown is not None and drawdown == 0.0:
        return "Mercado en máximo histórico"
    if drawdown is not None:
        return f"Caída del {_fmt_pct(abs(drawdown))} desde el máximo"
    return "No disponible"


# ---------------------------------------------------------------------------
# Estado por patrimonio -- compact per-patrimonio helpers
# ---------------------------------------------------------------------------


def liquidity_status(actual, floor, ceiling) -> tuple:
    if actual is None or floor is None:
        return "Sin datos", "neutral"
    if ceiling is not None and actual > ceiling:
        return "Por encima del techo", "warn"
    if actual < floor:
        return "Por debajo del suelo", "bad"
    return "Dentro de rango", "ok"


def liquidity_gap(actual, floor, ceiling, gap_floor, gap_ceiling):
    """
    Picks the one exceso/deficit figure that matches the current status,
    reusing the pre-audited spreadsheet formulas (never recomputed here):
    - Below suelo -> gap vs. suelo (how much is missing).
    - Above techo -> gap vs. techo (how much is over).
    - Within range -> gap vs. suelo (the buffer already secured).
    """
    if actual is None or floor is None:
        return None
    if ceiling is not None and actual > ceiling:
        return gap_ceiling
    return gap_floor


def load_patrimonio_breakdown(facts) -> dict:
    """Read reconciled subtotals from the stable Cajas table."""
    labels = ("Seguridad", "Motor", "Rentas pasivas")
    result = {}
    try:
        workbook = load_workbook("data/raw/personal_capacity_facts.xlsx", read_only=True, data_only=True)
        try:
            if "Cajas" not in workbook.sheetnames:
                return result
            rows = dict(enumerate(workbook["Cajas"].iter_rows(max_col=3, values_only=True), 1))
            for name, subtotal_rows in (("AMS", (8, 10, 13)), ("AML", (22, 25, 28))):
                total = facts.get(name, {}).get("Total patrimonio")
                if not isinstance(total, (int, float)) or not isfinite(total) or total <= 0:
                    continue
                entries = [rows.get(row, (None, None, None)) for row in subtotal_rows]
                if any(str(label).casefold() != f"Subtotal {expected}".casefold() or not isinstance(amount, (int, float))
                       or not isfinite(amount) or amount < 0
                       for expected, (_, label, amount) in zip(labels, entries)):
                    continue
                values = [entry[2] for entry in entries]
                if isclose(sum(values), total, rel_tol=0, abs_tol=0.01):
                    result[name] = (total, tuple(zip(labels, values)))
        finally:
            workbook.close()
    except (OSError, BadZipFile, ValueError):
        return {}
    return result


def patrimonio_money(value) -> str:
    if not isinstance(value, (int, float)) or not isfinite(value):
        return "Sin dato"
    return f"{value:,.0f}".replace(",", ".") + " €"


def patrimonio_structure(breakdown) -> tuple[str, str]:
    if breakdown is None:
        return "Sin dato", '<p class="patrimonio-note">Desglose de cajas no disponible.</p>'
    total, boxes = breakdown
    names = ("safety", "engine", "income")
    safety, engine, _ = (amount for _, amount in boxes)
    leader, largest = max(boxes, key=lambda box: box[1])
    ring = f"""
    <div class="patrimonio-ring" aria-hidden="true"
         style="--safety-end:{safety / total:.4%};--engine-end:{(safety + engine) / total:.4%}">
      <div class="patrimonio-ring-center"><strong>{_fmt_pct(largest / total)}</strong><span>{_esc(leader)}</span></div>
    </div>"""
    legend = "".join(
        f'<div><dt><i class="{style}" aria-hidden="true"></i>{_esc(label)}</dt>'
        f'<dd>{patrimonio_money(amount)} <span>{_fmt_pct(amount / total)}</span></dd></div>'
        for style, (label, amount) in zip(names, boxes)
    )
    body = f'<div class="patrimonio-composition">{ring}<dl class="patrimonio-legend">{legend}</dl></div>'
    return patrimonio_money(total), body


def patrimonio_liquidity(profile) -> str:
    actual, floor, ceiling = (profile[key] for key in ("liquidity_actual", "liquidity_floor", "liquidity_ceiling"))
    valid_range = all(isinstance(value, (int, float)) and isfinite(value) for value in (floor, ceiling))
    valid_range = valid_range and 0 <= floor < ceiling
    if not valid_range:
        return f'<h4>Liquidez</h4><strong class="patrimonio-liquid">{patrimonio_money(actual)}</strong><p class="patrimonio-note">Rango objetivo no disponible.</p>'

    if not isinstance(actual, (int, float)) or not isfinite(actual):
        actual = None
    status, color = liquidity_status(actual, floor, ceiling)
    gap = liquidity_gap(actual, floor, ceiling, profile["liquidity_gap_floor"], profile["liquidity_gap_ceiling"])
    gap_copy = {
        "bad": "Faltan {} para alcanzar el mínimo",
        "warn": "{} por encima del máximo",
        "ok": "{} de margen sobre el mínimo",
    }.get(color, "")
    note = f'<p class="patrimonio-note">{gap_copy.format(patrimonio_money(abs(gap)))}</p>' if gap_copy and isinstance(gap, (int, float)) and isfinite(gap) else ""
    maximum = max(ceiling * 1.15, actual or 0)
    marker = (f'<span class="patrimonio-marker {color}" style="left:{max(0, actual) / maximum:.4%}"></span>'
              if actual is not None else "")
    return f"""
    <h4>Liquidez</h4>
    <div class="patrimonio-liquid-head"><strong class="patrimonio-liquid">{patrimonio_money(actual)}</strong>{_pill(status, color)}</div>
    <div class="patrimonio-range" aria-hidden="true">
      <span class="patrimonio-target" style="left:{floor / maximum:.4%};width:{(ceiling - floor) / maximum:.4%}"></span>{marker}
    </div>
    <div class="patrimonio-bounds"><span>Mínimo <strong>{patrimonio_money(floor)}</strong></span><span>Máximo <strong>{patrimonio_money(ceiling)}</strong></span></div>
    {note}
    """


def patrimonio_card_html(name, profile, episode_active, *, refresh_warning=None) -> str:
    total, structure = patrimonio_structure(profile.get("breakdown"))
    title = {"AMS": "Patrimonio propio", "AML": "Patrimonio de los padres"}.get(name)
    subtitle = f'<p>{_esc(title)}</p>' if title else ""
    visual_class = " patrimonio-aml" if name == "AML" else ""
    income, expenses = (profile.get(key) for key in ("annual_income", "annual_expenses"))
    annual = ""
    if all(isinstance(value, (int, float)) and isfinite(value) for value in (income, expenses)):
        balance = income - expenses
        sign = "+" if balance > 0 else ""
        tone = "bad" if balance < 0 else "ok" if balance > 0 else "neutral"
        annual = f"""
        <dl class="patrimonio-cash">
          <div><dt>Ingresos anuales</dt><dd>{patrimonio_money(income)}</dd></div>
          <div><dt>Gastos anuales</dt><dd>{patrimonio_money(expenses)}</dd></div>
          <div><dt>Saldo anual</dt><dd class="{tone}">{sign}{patrimonio_money(balance)}</dd></div>
        </dl>"""

    posture = profile["combined"].posture_ceiling
    action, reason, mode = protocol_reading(profile, episode_active)
    approval = human_approval_short(profile["human_approval"], profile["human_approval_missing_reason"])
    deployment = dry_powder_short(profile["dry_powder"], profile["dry_powder_note"], episode_active)
    if profile["dry_powder"] and profile["dry_powder"].status == "authorized" and mode != "ready":
        deployment = "No habilitado"
    findings = other_findings(profile["personal_capacity"])
    more = ""
    if findings:
        details = "".join(f"<div><dt>{_esc(label)}</dt><dd>{_esc(verdict)}</dd></div>" for label, verdict in findings)
        more = f'<details class="section-details"><summary>Otros factores de capacidad</summary><dl class="patrimonio-status">{details}</dl></details>'
    if refresh_warning:
        action, reason, mode = "Datos sin actualizar", refresh_warning, "reserve"
        approval = deployment = "No evaluado"
        posture = "No evaluada"
        more = ""
    return f"""
    <article class="patrimonio-panel{visual_class}">
      <header class="patrimonio-header">
        <div><h3>{_esc(name)}</h3>{subtitle}</div>
        <div class="patrimonio-total"><span>{'Último patrimonio registrado' if refresh_warning else 'Patrimonio registrado'}</span><strong>{total}</strong></div>
      </header>
      <div class="patrimonio-body">
        <div class="patrimonio-action {mode}">
          <strong>{_esc(action)}</strong><span>{_esc(reason)}</span>
        </div>
        <div class="patrimonio-main">
          <section><h4>Estructura del patrimonio</h4>{structure}</section>
          <section>{patrimonio_liquidity(profile)}</section>
        </div>
        {annual}
        <dl class="patrimonio-permissions">
          <div><dt>Postura del SOP</dt><dd>{_pill(POSTURE_ES.get(posture, posture), POSTURE_COLOR.get(posture, 'neutral'))}</dd></div>
          <div><dt>Autorización humana</dt><dd>{_esc(approval)}</dd></div>
          <div><dt>Despliegue de liquidez</dt><dd>{_esc(deployment)}</dd></div>
        </dl>
        {more}
      </div>
    </article>
    """


def human_approval_short(ha, missing_reason) -> str:

    if ha is None:
        return "Sin registrar"

    if ha.state == "valid" and ha.pending_increase is None:
        posture = POSTURE_ES.get(ha.effective_posture_ceiling, ha.effective_posture_ceiling)
        return f"Vigente ({posture})"

    if ha.state == "valid" and ha.pending_increase is not None:
        posture = POSTURE_ES.get(ha.effective_posture_ceiling, ha.effective_posture_ceiling)
        return f"Vigente ({posture}); revisión {_esc(ha.pending_increase.effective_date)}"

    if ha.state == "under_cooling_off":
        pi = ha.pending_increase
        return f"En espera (hasta {_esc(pi.effective_date)})" if pi else "En espera"

    if ha.state == "expired":
        return "Caducado"

    if ha.state == "missing":
        return "Sin registrar"

    return ha.state


def dry_powder_short(dp, note, episode_active: bool) -> str:

    if not episode_active:
        return "Sin episodio mensual activo"

    if dp is None:
        return "No evaluable"

    mapping = {
        "authorized": f"Autorizado ({_fmt_amount(dp.authorized_amount)} €)",
        "ceiling reached": "Techo alcanzado",
        "cadence not met": "Cadencia no cumplida",
        "posture no deployment": "Sin despliegue permitido",
        FIRST_TRANCHE_THRESHOLD_NOT_MET: f"Primer tramo: requiere cierre al {_fmt_pct(FIRST_TRANCHE_DRAWDOWN)} o inferior",
    }
    return mapping.get(dp.status, dp.status)


def other_findings(pc) -> list:
    """Findings beyond liquidity -- liquidity has its own dedicated table."""

    findings = []
    for f in pc.failed_fields:
        if f == "liquidity_adequate":
            continue
        findings.append((FACT_FIELD_LABEL_ES.get(f, f).capitalize(), FACT_FIELD_SHORT_ES.get(f, "Limitado")))
    for f in pc.missing_fields:
        if f == "liquidity_adequate":
            continue
        findings.append((FACT_FIELD_LABEL_ES.get(f, f).capitalize(), "No medido"))
    return findings


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _card(title: str, body: str, accent: str = "") -> str:
    # accent (ok/warn/bad/neutral) reuses the same status color
    # vocabulary as .dot/.pill -- a colored left rule on the card that
    # carries the single dominant message, not a new color language.
    cls = f"card accent-{accent}" if accent else "card"
    return f'<section class="{cls}"><h2>{_esc(title)}</h2>{body}</section>'


def _pill(text: str, color_class: str) -> str:
    return f'<span class="pill {color_class}">{_esc(text)}</span>'


def _dot(color_class: str) -> str:
    return f'<span class="dot {color_class}"></span>'


def pe_month_window(day: date) -> list[date]:
    latest = day.year * 12 + day.month - 1
    return [date(index // 12, index % 12 + 1, 1)
            for index in range(latest - PE_CHART_MONTHS + 1, latest + 1)]


def _fmt_multiple(value: float) -> str:
    return f"{_fmt_num(value, 1)}×"


def _fmt_month(month: date) -> str:
    return month.strftime("%Y-%m")


def sp500_pe_card(market: dict, monthly, chart_months=None) -> str:
    latest = market["latest"]
    before_month = latest.year * 12 + latest.month - 1
    prices = {}
    earnings_by_month = {}
    if monthly is not None:
        for period, price, earnings in zip(
            monthly["Date"], to_numeric(monthly["P"], errors="coerce"),
            to_numeric(monthly["E"], errors="coerce"),
        ):
            year, month = year_month(period)
            month_index = year * 12 + month - 1
            if month_index >= before_month:
                continue
            if isfinite(price) and price > 0:
                prices[month_index] = price
            if isfinite(earnings):
                earnings_by_month[month_index] = earnings

    def monthly_per(index):
        earnings = earnings_by_month.get(index, 0)
        return prices[index] / earnings if index in prices and earnings > 0 else None

    per, reference = None, None
    basis = "Beneficios de Shiller no disponibles."
    reference_note = ""
    if earnings_by_month:
        end = max(earnings_by_month)
        earnings = earnings_by_month[end]
        period_label = f"{end // 12}-{end % 12 + 1:02d}"
        basis = f"Cierre FRED del {latest:%d/%m/%Y} ÷ beneficios de 12 meses de Shiller ({period_label})."
        if earnings > 0:
            per = market["close"] / earnings

        months = range(end - PE_REFERENCE_MONTHS + 1, end + 1)
        multiples = [monthly_per(month) for month in months]
        if all(value is not None for value in multiples):
            reference = sum(multiples) / PE_REFERENCE_MONTHS
            reference_note = f" Media mensual hasta {period_label}."

    chart_months = chart_months if chart_months is not None else pe_month_window(latest)
    history = [monthly_per(month.year * 12 + month.month - 1) for month in chart_months]
    return market_kpi(
        "PER histórico · 12 meses", per, _fmt_multiple, chart_months, history,
        format_date=_fmt_month, benchmark=("Media de 10 años", reference),
        footer=f'<p class="shiller-caption">{_esc(basis + reference_note)} Barras: precio y beneficios del mes en Shiller.</p>',
    )


def parse_factset_forward_pe(first_page: str, today: date) -> tuple[date, float, float] | None:
    published = factset_cover_date(first_page, today)
    if published is None:
        return None

    metrics = first_page.partition("Key Metrics")[2]
    valuation = re.search(
        r"Valuation:\s+The forward 12-month P/E ratio for the S\s*&\s*P 500 is (\d+(?:\.\d+)?)\."
        r".{0,180}?\b10-year average\s*(?:\(\s*|of\s+)(\d+(?:\.\d+)?)(?!\d|\.\d)",
        " ".join(metrics.split()),
        re.IGNORECASE,
    )
    if not valuation:
        return None
    multiple, average = float(valuation[1]), float(valuation[2])
    if not all(isfinite(value) and value > 0 for value in (multiple, average)):
        return None
    return published, multiple, average


def factset_cover_date(first_page: str, today: date) -> date | None:
    header, separator, _ = first_page.partition("Key Metrics")
    if not separator or "EARNINGS INSIGHT" not in header:
        return None
    match = re.search(r"^([A-Z][a-z]+ \d{1,2}, \d{4})\s*$", header, re.MULTILINE)
    if not match:
        return None
    try:
        published = datetime.strptime(match[1], "%B %d, %Y").date()
    except ValueError:
        return None
    return published if published <= today else None


def fetch_factset_report(url: str) -> tuple[bytes, str, str] | None:
    try:
        response = subprocess.check_output(
            ["curl", "-q", "--fail", "--silent", "--location", "--proto", "=https",
             "--max-time", "10", "--max-filesize", "5000000", "--write-out", "\n%{url_effective}", url],
            timeout=12,
        )
        pdf, _, final_url = response.rpartition(b"\n")
        source = final_url.decode("ascii")
        if not pdf.startswith(b"%PDF-") or not factset_pdf_url(source):
            return None
        cover = subprocess.run(
            ["/usr/bin/swift", "-e", FACTSET_FIRST_PAGE],
            input=pdf, capture_output=True, check=True, timeout=15,
        ).stdout.decode("utf-8")
    except (OSError, ValueError, subprocess.SubprocessError, UnicodeError):
        return None
    return pdf, source, cover


def factset_pdf_url(url: str) -> bool:
    parsed = urlsplit(url)
    return parsed.scheme == "https" and (parsed.hostname or "").endswith(".factset.com") and parsed.path.endswith(".pdf")


def load_factset_forward_pe(url=FACTSET_EARNINGS_INSIGHT, *, today=None) -> tuple[date, float, float] | None:
    report = fetch_factset_report(url)
    if report is None:
        return None
    return parse_factset_forward_pe(report[2], today or datetime.now(ZoneInfo("America/New_York")).date())


def find_factset_month(month: date, today: date) -> tuple[date, float, float] | None:
    next_month = date(month.year + (month.month == 12), month.month % 12 + 1, 1)
    candidate = next_month - timedelta(days=1)
    for offset in range(21):
        day = candidate - timedelta(days=offset)
        if day.month != month.month or day.weekday() not in (2, 3, 4):
            continue
        for suffix in ("", "A"):
            url = f"{FACTSET_ARCHIVE}{day:%m%d%y}{suffix}.pdf"
            report = load_factset_forward_pe(url, today=today)
            if report is not None and report[0] == day:
                return report
    return None


def load_factset_monthly_pe(months, latest_report, today: date) -> dict:
    try:
        cache = json.loads(FACTSET_MONTHLY_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    if not isinstance(cache, dict):
        cache = {}

    history = {}
    for month in months[:-1]:
        try:
            stamp, multiple, average = cache[_fmt_month(month)]
            published = date.fromisoformat(stamp)
            if published.replace(day=1) == month and all(isfinite(value) and value > 0 for value in (multiple, average)):
                history[month] = (published, multiple, average)
        except (KeyError, ValueError, TypeError):
            continue

    missing = [month for month in months[:-1] if month not in history]
    if missing:
        with ThreadPoolExecutor(max_workers=4) as pool:
            reports = pool.map(lambda month: find_factset_month(month, today), missing)
            for month, report in zip(missing, reports):
                if report is not None:
                    history[month] = report
        if history:
            pending = None
            try:
                FACTSET_MONTHLY_CACHE.parent.mkdir(parents=True, exist_ok=True)
                with NamedTemporaryFile(mode="w", encoding="utf-8", dir=FACTSET_MONTHLY_CACHE.parent, delete=False) as handle:
                    pending = Path(handle.name)
                    json.dump({_fmt_month(month): (published.isoformat(), multiple, average)
                               for month, (published, multiple, average) in history.items()}, handle)
                pending.replace(FACTSET_MONTHLY_CACHE)
            except OSError:
                if pending is not None:
                    pending.unlink(missing_ok=True)

    if latest_report is not None:
        report_month = latest_report[0].replace(day=1)
        if report_month in months and (report_month not in history or latest_report[0] >= history[report_month][0]):
            history[report_month] = latest_report
    return history


def sp500_forward_pe_card(valuation, chart_months, history) -> str:
    source = f'<a href="{FACTSET_EARNINGS_INSIGHT}">FactSet Earnings Insight</a>'
    history = history or {}
    values = [history[month][1] if month in history else None for month in chart_months]
    multiple, average = None, None
    basis = f"No se pudo verificar el último informe de {source}."
    if valuation is not None:
        published, multiple, average = valuation
        basis = f"Beneficios esperados · {source} · Informe del {published:%d/%m/%Y}."
    return market_kpi(
        "PER forward · 12 meses", multiple, _fmt_multiple, chart_months, values,
        format_date=_fmt_month, benchmark=("Media de 10 años", average),
        footer=f'<p class="shiller-caption">{basis} Barras: último informe localizado de cada mes.</p>',
    )


def sp500_ytd_caption(day: date, close: float, closes: dict[date, float], *, provisional: bool = False) -> str:
    december_end = date(day.year - 1, 12, 31)
    base_date = max((session for session in closes if date(day.year - 1, 12, 28) <= session <= december_end),
                    default=None)
    if base_date is None:
        return '<p class="panel-caption">En el año (YTD) · Sin referencia de cierre anual</p>'
    change = close / closes[base_date] - 1
    tone = "positive" if change > 0 else "negative" if change < 0 else "neutral"
    value = _es_decimal(f"{change:+.2%}") if change else "0,00%"
    marker = '<sup class="sp500-provisional-marker" aria-label="Dato provisional de Cboe">*</sup>' if provisional else ""
    return (
        f'<p class="panel-caption">En el año (YTD) · '
        f'<strong class="exchange-change {tone}">{value}{marker}</strong> · desde {base_date:%d/%m/%Y}</p>'
    )


def daily_sp500_card(market: dict | None, checked_at: datetime | None = None, cboe_readings=None) -> str:
    source = f'<a href="{FRED_SP500_SOURCE}">S&amp;P Dow Jones Indices vía FRED</a>'
    if market is None:
        return _card("Vigilancia diaria · S&P 500", f'<p>Datos diarios de FRED no disponibles.</p><p class="note">{source}</p>')

    reference_day = sp500_reference_day(checked_at)
    provisional, notice = sp500_provisional_close(market, cboe_readings, reference_day)
    pending = market["latest"] < reference_day
    status = ""
    if pending and (provisional is None or provisional[0] != reference_day):
        status = (
            f'<p class="caveat">Sin cierre FRED del {reference_day:%d/%m/%Y} '
            '(publicación pendiente o día sin sesión).</p>'
        )

    drawdown = market["drawdown"]
    if drawdown is None:
        signal, color = "Drawdown no evaluable", "neutral"
        peak_text = "Cobertura insuficiente para calcular el máximo de referencia."
    else:
        peak_text = (
            f"El mayor cierre del S&P 500 en el historial disponible de FRED fue "
            f"de {_fmt_amount(market['peak'])} puntos el {market['peak_date']:%d/%m/%Y}."
        )

    def format_change(value):
        return _es_decimal(f"{value:+.2%}")

    def format_session(session):
        return session.strftime("%d/%m/%Y")

    history = market["history"]
    change = market["change"]
    provisional_day = None
    note = ""
    if provisional:
        provisional_day, close, change, drawdown = provisional
        history = [*history, (provisional_day, change, drawdown)][-DAILY_SP500_CHART_SESSIONS:]
        priority = drawdown is not None and (
            drawdown < DAILY_SP500_PRIORITY or isclose(drawdown, DAILY_SP500_PRIORITY, abs_tol=1e-12)
        )
        priority_text = ' <strong>Alerta crítica.</strong>' if priority else ""
        note = f"""
        <p class="panel-caption sp500-source-note" id="revision-provisional-sp500"
           data-session="{provisional_day.isoformat()}" data-source="cboe" data-priority="{str(priority).lower()}">
          * Dato de <a href="{CBOE_SP500_CSV}">Cboe</a> ({_fmt_amount(close)} pts), pendiente de actualizar con FRED.{priority_text}
        </p>"""

    if drawdown is None:
        signal, color = "Caída no evaluable", "neutral"
    elif drawdown <= DAILY_SP500_PRIORITY or isclose(drawdown, DAILY_SP500_PRIORITY, abs_tol=1e-12):
        signal, color = "Alerta crítica · provisional" if provisional else "Alerta crítica", "bad"
    elif drawdown <= DAILY_SP500_REVIEW or isclose(drawdown, DAILY_SP500_REVIEW, abs_tol=1e-12):
        signal, color = "Revisar mercado", "warn"
    elif pending and not provisional:
        signal, color = "Sin alerta en el último cierre", "neutral"
    else:
        signal, color = "Sin alerta por caída", "ok"

    dates, changes, drawdowns = zip(*history)
    change_card = market_kpi(
        "Variación por sesión", change, format_change, dates, changes,
        format_date=format_session, color_by_sign=True, provisional_date=provisional_day,
    )
    drawdown_card = market_kpi(
        "Caída desde el máximo del S&P 500", drawdown, lambda value: _fmt_pct(value, 2), dates, drawdowns,
        format_date=format_session, color_by_sign=True,
        provisional_date=provisional_day if drawdown is not None else None,
        footer=(
            f'<p class="shiller-caption sp500-peak-caption">Máximo · {_fmt_amount(market["peak"])} pts · {market["peak_date"]:%d/%m/%Y}</p>'
            if drawdown is not None else ""
        ),
    )
    ytd = sp500_ytd_caption(
        dates[-1], provisional[1] if provisional else market["close"], market["closes"],
        provisional=provisional is not None,
    )
    previous_note = f"Frente al cierre FRED del {market['previous']:%d/%m/%Y}." if market["previous"] else ""
    body = f"""
    <div class="market-overview">
      <div class="market-snapshot">
        <div class="market-close">
          <p>Último cierre en FRED <strong>{_fmt_amount(market['close'])}</strong><time datetime="{market['latest'].isoformat()}">{market['latest']:%d/%m/%Y}</time></p>
        </div>
        <div class="headline-action {color}">{_dot(color)}{signal}</div>
      </div>
      {status}
      {notice}
    </div>
    <div class="daily-kpi-grid sp500-series">{change_card}{drawdown_card}</div>
    <footer class="watch-card-footer">
      {ytd}
      {note}
      <p class="panel-caption">{len(dates)} sesiones · {source}</p>
      <details class="section-details">
        <summary>Máximo de referencia y umbrales</summary>
        <p class="note">{peak_text} {previous_note}</p>
        <p class="note">Cobertura FRED: {market['first']:%d/%m/%Y} – {market['latest']:%d/%m/%Y}.</p>
        <p class="note">Revisión desde {_fmt_pct(DAILY_SP500_REVIEW)}; alerta crítica desde {_fmt_pct(DAILY_SP500_PRIORITY)}.
        El primer tramo requiere un cierre confirmado en {_fmt_pct(FIRST_TRANCHE_DRAWDOWN)} o inferior y superar los demás controles del SOP.
        Esta sección usa cierres publicados, no cotizaciones intradía.</p>
      </details>
    </footer>
    """
    return _card("Vigilancia diaria · S&P 500", body, accent=color)


def _read_ecb_exchange_rates(url: str) -> list[tuple[date, float]]:
    try:
        payload = subprocess.check_output(
            ["curl", "-q", "--fail", "--silent", "--location", "--proto", "=https",
             "--max-time", "10", url],
            timeout=12,
        )
        rows = csv.DictReader(StringIO(payload.decode("utf-8-sig")))
        if not {"KEY", "TIME_PERIOD", "OBS_VALUE"}.issubset(rows.fieldnames or ()):
            return []
        rates = {}
        for row in rows:
            if row["KEY"] != ECB_EUR_USD_SERIES:
                return []
            if row["OBS_VALUE"] in ("", "."):
                continue
            observed = date.fromisoformat(row["TIME_PERIOD"])
            rate = float(row["OBS_VALUE"])
            if observed in rates or not isfinite(rate) or rate <= 0:
                return []
            rates[observed] = rate
        return sorted(rates.items())
    except (OSError, subprocess.SubprocessError, csv.Error, ValueError, TypeError):
        return []


def load_ecb_exchange_rates() -> list[tuple[date, float]]:
    today = datetime.now(ZoneInfo("Europe/Madrid")).date()
    # In early January the latest BCE observation can still belong to December.
    reference_year = (today - timedelta(days=7)).year
    start = min(date(reference_year - 1, 12, 15), today - timedelta(days=45))
    observations = _read_ecb_exchange_rates(
        f"{ECB_EUR_USD_CSV}&startPeriod={start}&endPeriod={today}"
    )
    return observations or _read_ecb_exchange_rates(
        f"{ECB_EUR_USD_CSV}&lastNObservations={ECB_EUR_USD_CHART_OBSERVATIONS}&endPeriod={today}"
    )


def eur_usd_card(observations: list[tuple[date, float]]) -> str:
    source = f'<a href="{ECB_EUR_USD_SOURCE}">Banco Central Europeo</a>'
    title = "Vigilancia diaria · EUR/USD"
    if not observations:
        return _card(title, f'<p>Tipo de cambio no disponible.</p><p class="note">{source}</p>')

    dates, rates = zip(*observations[-ECB_EUR_USD_CHART_OBSERVATIONS:])
    delta_html = ""
    if len(rates) > 1:
        change = rates[-1] / rates[-2] - 1
        tone = "positive" if change > 0 else "negative" if change < 0 else "neutral"
        label = _es_decimal(f"{change:+.2%}") if change else "0,00%"
        description = f"Variación respecto al {dates[-2]:%d/%m/%Y}: {label}"
        delta_html = (
            f'<span class="exchange-change {tone}" title="{description}" '
            f'aria-label="{description}">{label}</span>'
        )
    previous_year = dates[-1].year - 1
    year_end = next(
        ((day, rate) for day, rate in reversed(observations)
         if day.year == previous_year and day.month == 12),
        None,
    )
    if year_end:
        base_date, base_rate = year_end
        ytd_change = rates[-1] / base_rate - 1
        tone = "positive" if ytd_change > 0 else "negative" if ytd_change < 0 else "neutral"
        label = _es_decimal(f"{ytd_change:+.2%}") if ytd_change else "0,00%"
        ytd = f'<strong class="exchange-change {tone}">{label}</strong> · desde {base_date:%d/%m/%Y}'
    else:
        ytd = "Sin referencia de cierre anual"
    details = (
        f'<p class="panel-caption">En el año (YTD) · {ytd}</p>'
        f'<p class="panel-caption">{len(dates)} publicaciones · {source}</p>'
    )
    kpi = market_kpi(
        "Dólares por euro", rates[-1], lambda rate: f"{_fmt_num(rate, 4)} USD", dates, rates,
        format_date=lambda observed: observed.strftime("%d/%m/%Y"),
        subtitle=f"Referencia del {dates[-1]:%d/%m/%Y}", footer=details, plot_points=True,
        value_suffix=delta_html, chart_heading="Evolución del tipo de cambio",
    )
    return _card(title, kpi)


VIX_SOURCE = "https://www.cboe.com/tradable-products/vix/vix-historical-data/"
VIX_CSV = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"
GOLD_SOURCE = "https://pmm.umicore.com/en/prices/gold/"
BITCOIN_SOURCE = "https://fred.stlouisfed.org/series/CBBTCUSD"
BITCOIN_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=CBBTCUSD"


def fetch_indicator(url: str) -> bytes:
    return subprocess.check_output(
        ["curl", "-q", "--fail", "--silent", "--location", "--proto", "=https",
         "--max-time", "10", "--max-filesize", "5000000", url],
        timeout=12,
    )


def load_indicator_series(url, date_column, value_column, *, separator=",", date_format="%Y-%m-%d",
                          today=None, limit=20, sessions_only=False):
    try:
        rows = csv.DictReader(StringIO(fetch_indicator(url).decode("utf-8-sig")), delimiter=separator)
        if not {date_column, value_column}.issubset(rows.fieldnames or ()):
            return []
        readings = {}
        for row in rows:
            day = datetime.strptime(row[date_column], date_format).date()
            raw_value = row[value_column]
            # ICE may publish weekend month-end adjustments and missing observations in FRED.
            if sessions_only and (day.weekday() >= 5 or raw_value in ("", ".")):
                continue
            value = float(raw_value.replace(",", ""))
            if day in readings or (today is not None and day > today) or not isfinite(value) or value <= 0:
                return []
            readings[day] = value
        return sorted(readings.items())[-limit:]
    except (OSError, subprocess.SubprocessError, csv.Error, ValueError, TypeError, AttributeError):
        return []


def load_credit_spreads(series_id: str, today: date) -> list:
    start = today - timedelta(days=60)
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={start}&coed={today}"
    csv_readings = load_indicator_series(url, "observation_date", series_id, today=today, limit=45, sessions_only=True)
    return csv_readings or [(day, value) for day, value in load_fred_table(series_id, today, sessions_only=True)
                            if day >= start]


def load_dashboard_sp500(today: date) -> dict | None:
    return load_daily_sp500() or sp500_market_from_closes(dict(load_fred_table("SP500", today, sessions_only=True)))


def load_dashboard_bitcoin(today: date) -> list:
    url = f"{BITCOIN_CSV}&cosd={today - timedelta(days=35)}&coed={today}"
    return (load_indicator_series(url, "observation_date", "CBBTCUSD", today=today)
            or load_fred_table("CBBTCUSD", today)[-20:])


def risk_market_card(data: dict) -> str:
    tiles = []
    rates = dict(data.get("eur_usd", []))
    for key, title, source, source_name, units in (
        ("gold", "Oro · referencia diaria", GOLD_SOURCE, "Umicore · precio de compra", "€/onza"),
        ("vix", "VIX · volatilidad esperada a 30 días", VIX_SOURCE, "Cboe · cierre", "puntos"),
        ("bitcoin", "Bitcoin · BTC/USD", BITCOIN_SOURCE, "Coinbase vía FRED · dato diario", "USD"),
    ):
        series = data.get(key, [])
        dates = [day for day, _ in series]
        values = [value for _, value in series]
        details = f'<p class="panel-caption"><a href="{source}">{source_name}</a>'
        if series:
            details += f' · {len(series)} publicaciones'
            if len(series) > 1:
                change = (_es_decimal(f"{values[-1] / values[-2] - 1:+.2%}") if key != "vix"
                          else f'{_es_decimal(f"{values[-1] - values[-2]:+.2f}")} pts')
                details += f' · Variación {change}'
        if key == "gold" and dates and dates[-1] in rates:
            usd = _fmt_amount(values[-1] * rates[dates[-1]])
            details += f'<br><strong>{usd} USD/oz</strong> · conversión BCE de la misma fecha'
        details += "</p>"
        tile = market_kpi(
            title, values[-1] if values else None,
            lambda value: f"{_fmt_amount(value)} {units}", dates, values,
            format_date=lambda day: day.strftime("%d/%m/%Y"),
            subtitle=f"Referencia del {dates[-1]:%d/%m/%Y}" if dates else "",
            footer=details, plot_points=True,
        )
        tiles.append(f'<div class="risk-tile" data-indicator="{key}">{tile}</div>')
    return _card("Oro, VIX y Bitcoin", f'<div class="daily-kpi-grid risk-grid">{"".join(tiles)}</div>')


def msci_threshold_bar(index, weight) -> str:
    low_red, low_amber, high_amber, high_red = MSCI_THRESHOLDS[index]
    regions = (
        [(0, low_red, "red"), (low_red, low_amber, "amber"), (low_amber, high_amber, "normal")]
        if low_red is not None else [(0, high_amber, "normal")]
    )
    regions.extend(((high_amber, high_red, "amber"), (high_red, 100, "red")))
    bands = "".join(
        f'<span class="msci-band {level}" style="width:{end - start}%"></span>'
        for start, end, level in regions
    )
    cuts = [(low_red, "límite inferior")] if low_red is not None else []
    cuts.append((high_red, "límite superior"))
    ticks = "".join(
        f'<span class="msci-tick" style="--at:{cut}%"></span>' for cut, _ in cuts
    )
    scale = "".join(
        f'<span class="msci-cut" style="--at:{cut}%">{cut}%</span>' for cut, _ in cuts
    )
    reading = valid_msci_weight(weight)
    if reading:
        marker = f'<span class="msci-marker" style="--at:{weight:.8g}%"></span>'
        description = f"Dato observado: {_fmt_rate(weight)}."
    else:
        marker = ""
        description = "Sin observación disponible."
    thresholds = "; ".join(f"{name}: {cut}%" for cut, name in cuts)
    return f"""
    <div class="msci-gauge" role="img" aria-label="{_esc(f'{description} Escala de 0 a 100%. Umbrales de revisión: {thresholds}.')}">
      <div class="msci-track">{bands}{ticks}{marker}</div>
      <div class="msci-axis"><span>0%</span>{scale}<span>100%</span></div>
    </div>"""


def msci_concentration_card(data: dict) -> str:
    rows = []
    fallback = data.get("msci_fallback", ())
    labels = {"normal": ("Dentro de banda", "ok"), "amber": ("Vigilar", "warn"),
              "red": ("Requiere revisión", "bad"), "pending": ("Sin dato", "neutral")}
    for index, title, source in (
        ("ACWI", "Peso de EE. UU. en MSCI ACWI", MSCI_ACWI_PDF),
        ("USA", "Peso de los 10 mayores valores en MSCI USA", MSCI_USA_PDF),
    ):
        reading = data.get(f"msci_{index.lower()}")
        value, last_checked, reason = "Sin dato", "Ficha mensual de MSCI", ""
        if reading is not None and valid_msci_weight(reading[1]):
            period, weight = reading
            value = _fmt_rate(weight)
            last_checked = f'Ficha MSCI · <time datetime="{period.isoformat()}">{period:%d/%m/%Y}</time>'
        else:
            weight = None
        signal = evaluate_msci_weight(index, weight)
        if signal.boundary is not None:
            direction = "por debajo de" if signal.direction == "below" else "por encima de"
            distance = _fmt_num(abs(weight - signal.boundary), 2)
            reason = f"{distance} pp {direction} {signal.boundary}%."
            if index == "ACWI" and signal.direction == "above":
                reason += " Riesgo de concentración, no pérdida de liderazgo."
        unavailable = '<span class="thesis-fallback">Último dato verificado · consulta pendiente</span>' if index in fallback else ""
        reason_html = f'<p class="thesis-meta">{_esc(reason)}</p>' if reason else ""
        rows.append(f"""
        <div class="thesis-indicator" data-msci-index="{index.lower()}" data-signal="{signal.level}">
          <div class="thesis-indicator-line msci-reading"><h4>{_esc(title)}</h4><div class="shiller-value">{value}</div></div>
          {msci_threshold_bar(index, weight)}
          <div class="thesis-indicator-line">{_pill(*labels[signal.level])}<a href="{source}">{last_checked}</a></div>
          {reason_html}{unavailable}
        </div>
        """)

    checked_at = data.get("msci_checked_at")
    checked = (
        f'Consulta MSCI: <time datetime="{checked_at.isoformat(timespec="minutes")}">{checked_at:%d/%m/%Y · %H:%M}</time>'
        if checked_at is not None else "Consulta MSCI sin hora verificada"
    )
    a_red_low, a_amber_low, a_amber_high, a_red_high = MSCI_THRESHOLDS["ACWI"]
    _, _, u_amber, u_red = MSCI_THRESHOLDS["USA"]
    return f"""
    <div id="concentracion">
      {''.join(rows)}
      <p class="thesis-meta">{checked}</p>
      <details class="section-details thesis-rules">
        <summary>Umbrales MSCI</summary>
        <p>ACWI: ámbar &lt;{a_amber_low}% o &gt;{a_amber_high}%; rojo &lt;{a_red_low}% o &gt;{a_red_high}%.</p>
        <p>Top 10 MSCI USA: ámbar &gt;{u_amber}%; rojo &gt;{u_red}%.</p>
      </details>
    </div>"""


SECTOR_SOURCE = "https://www.ssga.com/us/en/intermediary/etfs/state-street-spdr-sp-500-etf-trust-spy"
SECTOR_NAV_URL = "https://www.ssga.com/library-content/products/fund-data/etfs/us/navhist-us-en-{}.xlsx"
SECTOR_FUNDS = {
    "Information Technology": ("Tecnología", "XLK"),
    "Financials": ("Financieras", "XLF"),
    "Health Care": ("Salud", "XLV"),
    "Consumer Discretionary": ("Consumo discrecional", "XLY"),
    "Communication Services": ("Comunicaciones", "XLC"),
    "Industrials": ("Industriales", "XLI"),
    "Consumer Staples": ("Consumo básico", "XLP"),
    "Energy": ("Energía", "XLE"),
    "Utilities": ("Servicios públicos", "XLU"),
    "Materials": ("Materiales", "XLB"),
    "Real Estate": ("Inmobiliario", "XLRE"),
}
SECTOR_PE_DATE = date(2026, 11, 20)
SECTOR_PE_SOURCE = f"{FACTSET_ARCHIVE}112026.pdf#page=26"
SECTOR_FORWARD_PE = {
    "S&P 500": (17.1, 19.1),
    "Information Technology": (16.3, 23.1),
    "Financials": (14.4, 14.0),
    "Health Care": (18.8, 16.7),
    "Consumer Discretionary": (24.2, 25.6),
    "Communication Services": (15.8, 17.7),
    "Industrials": (21.3, 20.1),
    "Consumer Staples": (23.3, 20.2),
    "Energy": (11.5, 10.6),
    "Utilities": (16.7, 18.0),
    "Materials": (16.3, 17.8),
    "Real Estate": (17.4, 18.6),
}


def load_sector_weights(today: date) -> tuple[date, dict[str, float]] | None:
    try:
        page = fetch_indicator(SECTOR_SOURCE).decode("utf-8")
        block = re.search(r'<input\b[^>]*\bid="index-sector-breakdown"\s+value="([^"]+)"', page)
        if block is None:
            return None
        breakdown = json.loads(html.unescape(block[1]))
        as_of = datetime.strptime(breakdown["asOfDateSimple"], "%b %d %Y").date()
        weights = {}
        for row in breakdown["attrArray"]:
            sector = row["name"]["value"]
            weight = float(row["weight"]["originalValue"]) / 100
            if sector in weights or not isfinite(weight) or not 0 < weight < 1:
                return None
            weights[sector] = weight
        if as_of <= today and weights.keys() == SECTOR_FUNDS.keys() and abs(sum(weights.values()) - 1) < 0.002:
            return as_of, weights
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
        pass
    return None


def load_sector_nav(ticker: str, as_of: date) -> dict[date, float]:
    try:
        payload = fetch_indicator(SECTOR_NAV_URL.format(ticker.lower()))
        workbook = load_workbook(BytesIO(payload), read_only=True, data_only=True)
        try:
            rows = workbook["navhist"].iter_rows(max_col=2, values_only=True)
            next(rows)
            if next(rows) != ("Ticker Symbol:", ticker):
                return {}
            next(rows)
            if next(rows) != ("Date", "NAV"):
                return {}
            values = {}
            for raw_date, raw_nav in rows:
                if raw_date is None:
                    continue
                day = datetime.strptime(raw_date, "%d-%b-%Y").date()
                if day > as_of:
                    continue
                if day.year < as_of.year - 1:
                    break
                nav = float(raw_nav)
                if day in values or not isfinite(nav) or nav <= 0:
                    return {}
                values[day] = nav
            return values
        finally:
            workbook.close()
    except (OSError, subprocess.SubprocessError, BadZipFile, KeyError, TypeError, ValueError, StopIteration):
        return {}


def sector_contributions(rows, period):
    initial_weights = [row["weight"] / (1 + row[period]) for row in rows]
    initial_total = sum(initial_weights)
    return [
        {**row, "contribution": weight * row[period] / initial_total}
        for row, weight in zip(rows, initial_weights)
    ]


def sector_snapshot(as_of, weights, prices) -> dict | None:
    calendar = sorted(day for day in prices["SPY"] if day <= as_of)
    if len(calendar) < 21 or calendar[-1] != as_of:
        return None
    year_end = max((day for day in calendar if day.year < as_of.year), default=None)
    if year_end is None or year_end.year != as_of.year - 1 or year_end.month != 12 or year_end.day < 28:
        return None
    start_5, start_20 = calendar[-6], calendar[-21]
    required = {as_of, start_5, start_20, year_end}
    rows = []
    for sector, (label, ticker) in SECTOR_FUNDS.items():
        series = prices[ticker]
        if not required.issubset(series):
            return None
        close = series[as_of]
        rows.append({
            "label": label, "ticker": ticker, "weight": weights[sector],
            "move_5": close / series[start_5] - 1, "move_20": close / series[start_20] - 1,
            "ytd": close / series[year_end] - 1,
        })
    return {"date": as_of, "start_5": start_5, "start_20": start_20, "year_end": year_end,
            "rows": sector_contributions(rows, "move_20")}


def load_sector_snapshot(today: date) -> dict | None:
    reading = load_sector_weights(today)
    if reading is None:
        return None
    as_of, weights = reading
    tickers = ["SPY", *(ticker for _, ticker in SECTOR_FUNDS.values())]
    with ThreadPoolExecutor(max_workers=5) as pool:
        prices = dict(zip(tickers, pool.map(lambda ticker: load_sector_nav(ticker, as_of), tickers)))
    return sector_snapshot(as_of, weights, prices)


def sector_pressure(rows):
    falling = sum(row["move_20"] < 0 for row in rows)
    negative = sorted(
        (row for row in rows if row["contribution"] < 0),
        key=lambda row: row["contribution"],
    )
    gross_loss = -sum(row["contribution"] for row in negative)
    top = negative[:2]
    top_share = -sum(row["contribution"] for row in top) / gross_loss if negative else None
    leader_share = -negative[0]["contribution"] / gross_loss if negative else None
    return falling, top, top_share, leader_share


def sector_reading(rows, market_move) -> str:
    falling, top, top_share, leader_share = sector_pressure(rows)

    if abs(market_move) < 0.00005:
        title = "Balance de mercado prácticamente plano"
    elif market_move > 0:
        title = "Subida con retrocesos sectoriales" if falling else "Subida sin sectores a la baja"
    else:
        title = "Caída extendida" if falling * 2 > len(rows) else "Caída en una minoría de sectores"
        if falling * 2 > len(rows) and len(top) == 2 and top_share > 0.5:
            title += f", aunque el {_fmt_num(top_share * 100)} % de los aportes negativos se concentra en dos sectores"

    if top:
        concentration = _fmt_pct(top_share)
        names = " y ".join(row["label"] for row in top)
        label = "De los aportes negativos · dos mayores lastres" if len(top) == 2 else "De los aportes negativos · un único lastre"
        top_context = f'<p class="sector-reading-note">{_esc(names)}</p>'
    else:
        concentration, label, top_context = "—", "Sin aportes negativos", ""
    leader = (
        f'<p class="sector-reading-note">{_esc(top[0]["label"])} explica '
        f'{_fmt_pct(leader_share)} de los aportes negativos.</p>'
        if len(top) == 2 else ""
    )
    return f"""
    <div class="sector-reading">
      <h3>{_esc(title)}</h3>
      <div class="sector-reading-grid">
        <div><span>Sectores a la baja</span><strong>{falling} <small>de {len(rows)}</small></strong></div>
        <div><span>{label}</span><strong>{concentration}</strong>{top_context}</div>
      </div>
      {leader}
      <p class="sector-reading-note">Lectura de las últimas 20 sesiones · Causa por confirmar</p>
    </div>
    """


def sector_move_value(value, suffix="%"):
    if value is None:
        return "Sin dato"
    if abs(value) < 0.00005:
        return f"0,00 {suffix}"
    tone = "sector-loss" if value < 0 else "sector-gain"
    return f'<span class="{tone}">{_es_decimal(f"{value * 100:+.2f}")} {suffix}</span>'


def sector_cascade_cell(value, start, end, position, *, total=False) -> str:
    tone = "total" if total else "flat" if abs(value) < 0.00005 else "loss" if value < 0 else "gain"
    span = abs(position(end) - position(start))
    style = f"--step-start:{position(start):.4f}%;--step-end:{position(end):.4f}%"
    accumulated = _es_decimal(f"{end * 100:+.2f}") if abs(end) >= 0.00005 else "0,00"
    return f"""
    <td class="sector-cascade-cell" style="{style}">
      <span class="sector-cascade-plot" aria-hidden="true">
        <i class="sector-cascade-bar {tone}" style="left:{position(min(start, end)):.4f}%;width:{span:.4f}%"></i>
        <i class="sector-cascade-end {tone}"></i>
      </span>
      <strong class="sector-cascade-value">{sector_move_value(value, 'pp')}</strong>
      {f'<small class="sector-cascade-running" aria-label="Acumulado: {accumulated} puntos porcentuales">Acum. {accumulated}</small>' if not total else ''}
    </td>"""


def sector_period_tables(rows, index_moves, columns, period, start_date) -> str:
    period_title = dict(columns)[period]
    total = sum(row["contribution"] for row in rows)
    index_move = index_moves[period]
    residual = index_move - total if index_move is not None else None
    reconciliation = (
        f'<p class="panel-caption">Diferencia entre FRED y la suma sectorial estimada: {sector_move_value(residual, "pp")}.</p>'
        if residual is not None else ""
    )
    low = sum(min(0, row["contribution"]) for row in rows)
    high = sum(max(0, row["contribution"]) for row in rows)
    padding = (high - low) * 0.045 or 0.01

    def position(value):
        return (value - low + padding) / (high - low + 2 * padding) * 100

    ticks = [0.0]
    tick_decimals = 0
    if high > low:
        target = (high - low) / 3
        scale = 10 ** floor(log10(target))
        step = min((scale * multiplier for multiplier in (1, 2, 5, 10)), key=lambda value: abs(value - target))
        tick_decimals = max(0, -floor(log10(step * 100)))
        ticks = [i * step for i in range(ceil((low - padding) / step), floor((high + padding) / step) + 1)]
    axis = "".join(
        f'<i style="left:{position(tick):.4f}%">{_fmt_num(tick * 100, tick_decimals)}</i>' for tick in ticks
    )
    guides = ",".join(
        f'linear-gradient(#dce7ed,#dce7ed) {position(tick):.4f}% 0 / 1px 100% no-repeat'
        for tick in ticks if tick
    ) or "none"
    index_row = f"""
        <tr class="sector-index-row"><th scope="row">S&amp;P 500<small>Índice · FRED</small></th>
          <td>100 %</td>{''.join(f'<td>{sector_move_value(move)}</td>' for move in index_moves.values())}
          <td class="sector-cascade-scale" aria-label="Escala del aporte acumulado en puntos porcentuales">
            <span class="sector-cascade-axis" aria-hidden="true">{axis}</span>
            <small>Escala · pp</small>
          </td>
        </tr>"""

    total_row = (
        '<tfoot><tr class="sector-total-row"><th scope="row" colspan="5">Suma sectorial estimada</th>'
        + sector_cascade_cell(total, 0, total, position, total=True)
        + '</tr></tfoot>'
    )
    period_options = "".join(
        f'<option value="{key}"{" selected" if key == period else ""}>{dict(columns)[key]}</option>'
        for key in ("ytd", "move_20", "move_5")
    )
    period_select = f'<select class="sector-period-select" aria-label="Periodo del aporte">{period_options}</select>'
    tables = []
    for selected, selected_label in columns:
        headers = []
        for key, label in columns:
            order = ' aria-sort="descending"' if key == selected else ""
            arrow = ' <span aria-hidden="true">↓</span>' if key == selected else ""
            cell = f'<label for="sector-order-{key}">{label}{arrow}</label>'
            if key == "contribution":
                cell = f'<div class="sector-period-heading">{cell}{period_select}</div>'
            headers.append(f'<th scope="col"{order}>{cell}</th>')
        ordered = sorted(rows, key=lambda row: row[selected], reverse=True)
        body = []
        accumulated = 0.0
        for row in ordered:
            contribution = row["contribution"]
            end = accumulated + contribution
            body.append(f"""
            <tr><th scope="row">{_esc(row['label'])}<small>{row['ticker']}</small></th>
              <td>{_fmt_pct(row['weight'], 2)}</td><td>{sector_move_value(row['move_5'])}</td>
              <td>{sector_move_value(row['move_20'])}</td><td>{sector_move_value(row['ytd'])}</td>
              {sector_cascade_cell(contribution, accumulated, end, position)}
            </tr>""")
            accumulated = end
        reference_order = f' data-order="{selected}"' if period == "move_20" else ""
        tables.append(f"""
        <table class="sector-table sector-sorted sector-movement-table" data-sort="{selected}"{reference_order} aria-label="Aportes de {period_title}, ordenados por {selected_label}" style="--cascade-zero:{position(0):.4f}%;--cascade-guides:{guides}">
          <thead><tr><th scope="col">Sector</th>{''.join(headers)}</tr></thead>
          <tbody>{index_row}{''.join(body)}</tbody>
          {total_row}
        </table>
        """)
    return f"""
    <div class="sector-period" data-period="{period}">
      <p class="panel-caption">Aporte desde el cierre del {start_date:%d/%m/%Y}.</p>
      <div class="sector-table-wrap" tabindex="0" role="region" aria-label="Desglose sectorial">
        {''.join(tables)}
      </div>
      {reconciliation}
    </div>"""


def sector_movement(snapshot: dict | None, closes: dict) -> str:
    if snapshot is None:
        return "<p>Desglose no disponible con un cierre común y cobertura de los 11 sectores.</p>"

    rows = sorted(snapshot["rows"], key=lambda row: row["weight"], reverse=True)
    total = sum(row["contribution"] for row in rows)
    periods = (("move_5", "5 sesiones", "start_5"), ("move_20", "20 sesiones", "start_20"), ("ytd", "YTD", "year_end"))
    columns = (("weight", "Peso"), *((key, label) for key, label, _ in periods), ("contribution", "Aporte est."))
    latest = closes.get(snapshot["date"])
    index_moves = {}
    controls = []
    for key, _, start_key in periods:
        start = closes.get(snapshot[start_key])
        index_moves[key] = latest / start - 1 if latest is not None and start is not None else None
    for key, label in columns:
        checked = " checked" if key == "weight" else ""
        controls.append(f'<label><input id="sector-order-{key}" name="sector-order" type="radio"{checked}><span>{label}</span></label>')
    tables = "".join(
        sector_period_tables(rows if key == "move_20" else sector_contributions(rows, key),
                             index_moves, columns, key, snapshot[start_key])
        for key, _, start_key in periods
    )
    reading = sector_reading(rows, index_moves["move_20"] if index_moves["move_20"] is not None else total)
    return f"""
    {reading}
    <p class="panel-caption">Cierre común <strong>{snapshot['date']:%d/%m/%Y}</strong> · Rentabilidad aproximada por ETF sectoriales · USD</p>
    <div class="sector-order" data-selected-period="move_20">
      <fieldset class="sector-order-controls"><legend>Ordenar de mayor a menor</legend>{''.join(controls)}</fieldset>
      {tables}
    </div>
    <script>
      (() => {{
        const order = document.currentScript.previousElementSibling;
        order.addEventListener("change", (event) => {{
          const select = event.target;
          if (!select.matches(".sector-period-select")) return;
          const period = select.value;
          const sort = select.closest("table").dataset.sort;
          const previousScroll = select.closest(".sector-table-wrap").scrollLeft;
          select.value = order.dataset.selectedPeriod;
          order.dataset.selectedPeriod = period;
          const next = order.querySelector(`[data-period="${{period}}"] [data-sort="${{sort}}"] .sector-period-select`);
          next.closest(".sector-table-wrap").scrollLeft = previousScroll;
          next.focus({{preventScroll: true}});
        }});
      }})();
    </script>
    <details class="section-details"><summary>Fuentes y método</summary>
      <p>La fila del índice usa <a href="{FRED_SP500_SOURCE}">cierres de FRED</a> en las mismas fechas. Si falta un cierre, se deja sin dato.</p>
      <p>Peso del índice publicado por <a href="{SECTOR_SOURCE}">State Street</a>. Rentabilidad aproximada por la variación del valor liquidativo de sus ETF sectoriales, sin reinvertir distribuciones. YTD desde el cierre del {snapshot['year_end']:%d/%m/%Y}.</p>
      <p>En cada periodo, el aporte estimado resulta de multiplicar la rentabilidad sectorial por el peso al inicio del periodo. Ese peso se reconstruye a partir del peso final y se normaliza al 100 %. Puede diferir de la atribución oficial del índice.</p>
      <p>La cascada parte de 0. Cada barra empieza en el acumulado de la fila anterior y sigue el orden visible de la tabla. La última barra compara el acumulado final con 0.</p>
      <p>La concentración divide el aporte de los sectores que más restan entre la suma de todos los aportes negativos, antes de compensar con los sectores que suben. En el titular, «extendida» indica que baja la mayoría de los sectores. Se destaca la concentración cuando los dos sectores que más restan explican más de la mitad de los aportes negativos. El sentido del mercado toma el retorno de FRED en las mismas fechas o, cuando falta, la suma sectorial estimada.</p>
    </details>
    """


def sector_valuation() -> str:
    rows = [
        (label, *SECTOR_FORWARD_PE[key])
        for key, label in [("S&P 500", "S&P 500"), *((key, fund[0]) for key, fund in SECTOR_FUNDS.items())]
    ]
    index, *sectors = rows
    sectors.sort(key=lambda row: row[1] / row[2], reverse=True)
    scale = max(abs(current / mean - 1) for _, current, mean in rows) or 1
    lines = []
    for rank, (label, current, mean) in enumerate([index, *sectors]):
        difference = current / mean - 1
        direction = "down" if difference < 0 else "up"
        row_class = ' class="sector-index-row"' if rank == 0 else ""
        change = _es_decimal(f"{difference * 100:+.1f}") if difference else "0,0"
        lines.append(f"""
        <tr{row_class}><th scope="row">{_esc(label)}</th>
          <td>{_fmt_multiple(current)}</td><td>{_fmt_multiple(mean)}</td>
          <td><div class="sector-contribution">
            <span class="sector-track valuation-track" aria-hidden="true"><i class="{direction}" style="width:{abs(difference) / scale * 50:.2f}%"></i></span>
            <span>{change} %</span>
          </div></td>
        </tr>""")
    return f"""
    <p class="panel-caption">Beneficios esperados a 12 meses · <a href="{SECTOR_PE_SOURCE}">Ficha de FactSet del {SECTOR_PE_DATE:%d/%m/%Y} · p. 26</a> · Lectura verificada del informe</p>
    <div class="sector-table-wrap" tabindex="0" role="region" aria-label="Valoración sectorial">
      <table class="sector-table sector-valuation-table">
        <thead><tr><th scope="col">Sector</th><th scope="col">PER forward</th>
          <th scope="col">Media de 10 años</th><th scope="col">Frente a su media</th></tr></thead>
        <tbody>{''.join(lines)}</tbody>
      </table>
    </div>
    <p class="panel-caption">A la izquierda, descuento frente a su media. A la derecha, prima.</p>
    """


def sectors_card(snapshot: dict | None, closes: dict) -> str:
    return _card("Sectores del S&P 500", f"""
    <details class="sector-view" open>
      <summary>Movimiento</summary>
      {sector_movement(snapshot, closes)}
    </details>
    <details class="sector-view">
      <summary>Valoración · PER forward</summary>
      {sector_valuation()}
    </details>
    """)


def protocol_reading(profile, episode_active) -> tuple[str, str, str]:
    if not episode_active:
        return "Reservar", "Sin episodio mensual activo", "reserve"
    posture = profile["combined"].posture_ceiling
    result = profile["dry_powder"]
    if posture == "Prepare":
        return "Preparar revisión", "La postura vigente permite preparar la revisión", "reserve"
    if posture in ("Conserve", "Blocked"):
        return "Reservar", f"Postura del SOP · {POSTURE_ES[posture]}", "reserve"
    if result is None:
        return "Evaluación pendiente", "No hay un tramo evaluado en el registro", "reserve"
    if result.status == "authorized" and result.authorized_amount > 0:
        approval = profile["human_approval"]
        allowed = (
            approval is not None and approval.state == VALID and not approval.blocked
            and POSTURE_ORDER.get(approval.effective_posture_ceiling, -1) >= POSTURE_ORDER[posture]
        )
        if not allowed:
            return "Reservar", "La aprobación humana no cubre este tramo", "reserve"
        return "Tramo habilitado", f"Importe según protocolo · {_fmt_amount(result.authorized_amount)} €", "ready"
    return "Reservar", dry_powder_short(result, profile["dry_powder_note"], True), "reserve"


def sp500_provisional_close(market, readings, expected: date) -> tuple[tuple[date, float, float, float | None] | None, str]:
    if not readings:
        return None, ""
    cboe = dict(readings)
    latest = market["latest"]
    # Compare overlapping closes even when FRED has caught up.
    for session in (latest, market.get("previous")):
        if session in cboe and not isclose(cboe[session], market["closes"][session], rel_tol=0, abs_tol=0.005):
            return None, f"""
            <aside class="brief-market-review" id="revision-provisional-sp500" data-session="{session.isoformat()}">
              <strong>Discrepancia entre cierres del {session:%d/%m/%Y}</strong>
              <p>FRED publica {_fmt_num(market['closes'][session], 2)} puntos.
                 <a href="{CBOE_SP500_CSV}">Cboe</a> publica {_fmt_num(cboe[session], 2)}.
                 El panel utiliza el cierre de FRED.</p>
            </aside>"""
    if latest not in cboe:
        return None, ""
    session = max((day for day in cboe if latest < day <= expected), default=None)
    if session is None:
        return None, ""
    previous_cboe = max(day for day in cboe if day < session)
    close = cboe[session]
    change = close / cboe[previous_cboe] - 1
    drawdown = min(0.0, close / market["peak"] - 1) if market["peak"] is not None else None
    return (session, close, change, drawdown), ""


FACTSET_EARNINGS_FRESH_DAYS = 7
FACTSET_EARNINGS_OCR = r"""
import Foundation
import PDFKit
import Vision
import AppKit

let args = CommandLine.arguments
guard args.count == 3, let quarter = Int(args[1]), let year = Int(args[2]),
      let document = PDFDocument(data: FileHandle.standardInput.readDataToEndOfFile()),
      let contents = document.page(at: 1)?.string else { exit(1) }
let period = quarter == 0 ? "CY\(year % 100)" : "Q\(quarter)\(year % 100)"
let entry = "\(period) Earnings & Revenue Growth "
let pages = contents.components(separatedBy: .newlines).compactMap { line -> Int? in
    let normalized = line.split(whereSeparator: { $0.isWhitespace }).joined(separator: " ")
    guard normalized.hasPrefix(entry) else { return nil }
    return Int(normalized.dropFirst(entry.count))
}
guard pages.count == 1, let pageNumber = pages.first, pageNumber > 2,
      let page = document.page(at: pageNumber - 1) else { exit(1) }
let thumbnail = page.thumbnail(of: CGSize(width: 2448, height: 3168), for: .mediaBox)
var bounds = CGRect(origin: .zero, size: thumbnail.size)
guard let image = thumbnail.cgImage(forProposedRect: &bounds, context: nil, hints: nil) else { exit(1) }

func scan(_ left: Double, _ right: Double, _ bottom: Double, _ top: Double) throws -> [String] {
    let area = CGRect(x: left * Double(image.width), y: (1 - top) * Double(image.height),
                      width: (right - left) * Double(image.width), height: (top - bottom) * Double(image.height))
    guard let fragment = image.cropping(to: area.integral) else { return [] }
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = false
    try VNImageRequestHandler(cgImage: fragment).perform([request])
    return (request.results ?? []).sorted { $0.boundingBox.midY > $1.boundingBox.midY }.compactMap { observation in
        if let result = observation.topCandidates(1).first, result.confidence >= 0.9 { return result.string }
        return nil
    }
}

let heading = try scan(0.17, 0.83, 0.802, 0.853)
let rowLabels = try scan(0.08, 0.137, 0.486, 0.512)
let columns = try (0..<12).map { col in
    let x = 0.137 + Double(col) * 0.0615
    return try scan(x + 0.001, x + 0.061, 0.486, 0.528)
}
let figures = try (0..<12).map { col in
    let x = 0.137 + Double(col) * 0.0615
    return try scan(x, x + 0.0615, 0.486, 0.507)
}
let prose = (2..<(pageNumber - 1)).compactMap { document.page(at: $0)?.string }.joined(separator: " ")
let data: [String: Any] = ["heading": heading, "row_labels": rowLabels, "columns": columns,
                           "figures": figures, "page": pageNumber, "prose": prose]
FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: data))
"""

FACTSET_EARNINGS_SECTORS = {
    "sp500": "S&P 500",
    "infotechnology": "Tecnología",
    "commservices": "Comunicaciones",
    "energy": "Energía",
    "materials": "Materiales",
    "healthcare": "Salud",
    "financials": "Financieras",
    "consumerdisc": "Consumo discrecional",
    "realestate": "Inmobiliario",
    "utilities": "Servicios públicos",
    "consumerstaples": "Consumo básico",
    "industrials": "Industriales",
}


@dataclass(frozen=True)
class FactSetMarketContext:
    published: date
    source: str
    index_growth: tuple[int, int, float] | None
    valuation: tuple[date, float, float] | None


def parse_factset_market_context(cover: str, today: date, source: str) -> FactSetMarketContext | None:
    published = factset_cover_date(cover, today)
    if published is None:
        return None
    metrics = " ".join(cover.partition("Key Metrics")[2].split())
    earnings = re.search(
        r"Earnings Growth:\s+For Q([1-4]) (\d{4}), the estimated \(year-over-year\) "
        r"earnings growth rate for the S\s*&\s*P 500 is ([+−-]?\d+(?:\.\d+)?)%",
        metrics,
        re.IGNORECASE,
    )
    index_growth = None
    if earnings:
        growth = float(earnings[3].replace("−", "-"))
        if isfinite(growth) and growth >= -100:
            index_growth = (int(earnings[1]), int(earnings[2]), growth)
    return FactSetMarketContext(published, source, index_growth, parse_factset_forward_pe(cover, today))


@dataclass(frozen=True)
class FactSetEarnings:
    published: date
    baseline: date
    quarter: int
    source: str
    page: int
    rows: tuple[tuple[str, float, float], ...]
    digest: str
    observed_at: datetime
    baseline_per: float | None = None

    @property
    def period(self) -> str:
        return f"{self.quarter}.º trimestre de {self.published.year}"

    @property
    def revisions(self) -> dict[str, float]:
        return {name: round(latest - base, 1) for name, base, latest in self.rows}


def factset_quarter(published: date) -> tuple[int, date]:
    quarter = (published.month - 1) // 3 + 1
    baseline = date(published.year, 3 * quarter - 2, 1) - timedelta(days=1)
    return quarter, baseline


def parse_factset_growth(payload: dict, period: str, baseline: date) -> dict | None:
    if " ".join(payload["heading"]) != f"S&P 500 Earnings Growth (Y/Y): {period} (Source: FactSet)":
        return None
    months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    if [re.sub(r"[^a-zA-Z0-9]", "", label).lower() for label in payload["row_labels"]] != [
        "today", f"{baseline.day}{months[baseline.month - 1].lower()}",
    ]:
        return None

    def normalized_sign(text):
        return "".join(text.split()).replace("−", "-")

    columns, figures = payload["columns"], payload["figures"]
    if len(columns) != len(figures) or len(columns) != len(FACTSET_EARNINGS_SECTORS):
        return None
    rates = {}
    for column, verification in zip(columns, figures):
        if len(column) < 3 or len(verification) != 2:
            return None
        name = re.sub(r"[^a-z0-9]", "", "".join(column[:-2]).lower())
        expected = [normalized_sign(text) for text in verification]
        if (name not in FACTSET_EARNINGS_SECTORS or name in rates
                or [normalized_sign(text) for text in column[-2:]] != expected
                or not all(re.fullmatch(r"[+-]?\d{1,4}\.\d%", value) for value in expected)):
            return None
        latest, base = (float(value[:-1]) for value in expected)
        rates[name] = (base, latest)

    prose = " ".join(payload["prose"].split())
    index_rates = {
        float(value) for value in re.findall(
            rf"\bFor {period}, [^.]{{0,90}}?earnings growth(?: rate)? of ([+-]?\d+\.\d)%",
            prose, re.IGNORECASE,
        )
    }
    if index_rates != {rates["sp500"][1]}:
        return None
    return rates


def parse_factset_earnings(payload: dict, published: date, source: str, digest: str) -> FactSetEarnings | None:
    quarter, baseline = factset_quarter(published)
    rates = parse_factset_growth(payload, f"Q{quarter} {published.year}", baseline)
    if rates is None:
        return None
    prose = " ".join(payload["prose"].split())
    earlier_per = re.search(
        rf"forward P/E ratio of (\d+(?:\.\d+)?) recorded at the end of the .{{0,22}} quarter"
        rf" \({baseline.strftime('%B')} {baseline.day}\)", prose, re.IGNORECASE,
    )
    return FactSetEarnings(
        published, baseline, quarter, source, payload["page"],
        tuple((label, *rates[key]) for key, label in FACTSET_EARNINGS_SECTORS.items()),
        digest, datetime.now(ZoneInfo("UTC")), float(earlier_per[1]) if earlier_per else None,
    )


def latest_factset_earnings(today: date) -> FactSetEarnings | None:
    latest = None
    for path in FACTSET_EARNINGS_ARCHIVE.glob("*.json"):
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
            published, baseline = (date.fromisoformat(item[key]) for key in ("published", "baseline"))
            observed_at = datetime.fromisoformat(item["observed_at"])
            quarter, expected_baseline = factset_quarter(published)
            rows = tuple(tuple(row) for row in item["rows"])
            digest = item["digest"]
            if (published > today or (quarter, expected_baseline) != (item["quarter"], baseline)
                    or observed_at.tzinfo is None or not factset_pdf_url(item["source"])
                    or not re.fullmatch(r"[a-f0-9]{64}", digest)
                    or path.stem != f"{published}-{digest}" or not path.with_suffix(".pdf").is_file()
                    or type(item["page"]) is not int or item["page"] <= 2
                    or tuple(name for name, _, _ in rows) != tuple(FACTSET_EARNINGS_SECTORS.values())
                    or not all(isfinite(value) for _, base, current in rows for value in (base, current))
                    or (item["baseline_per"] is not None and not 0 < item["baseline_per"] < 1000)):
                continue
            if ((latest is None or (published, observed_at) > (latest.published, latest.observed_at))
                    and sha256(path.with_suffix(".pdf").read_bytes()).hexdigest() == digest):
                latest = FactSetEarnings(published, baseline, quarter, item["source"], item["page"],
                                         rows, digest, observed_at, item["baseline_per"])
        except (OSError, KeyError, ValueError, TypeError, AttributeError):
            continue
    return latest


def archive_factset_earnings(report: FactSetEarnings, pdf: bytes) -> None:
    FACTSET_EARNINGS_ARCHIVE.mkdir(parents=True, exist_ok=True)
    name = f"{report.published}-{report.digest}"
    metadata = {
        "published": report.published.isoformat(), "baseline": report.baseline.isoformat(),
        "quarter": report.quarter, "source": report.source, "page": report.page, "rows": report.rows,
        "digest": report.digest, "observed_at": report.observed_at.isoformat(),
        "baseline_per": report.baseline_per,
    }
    for suffix, payload in (("pdf", pdf), ("json", json.dumps(metadata, ensure_ascii=False).encode("utf-8"))):
        pending = None
        try:
            with NamedTemporaryFile(dir=FACTSET_EARNINGS_ARCHIVE, delete=False) as handle:
                pending = Path(handle.name)
                handle.write(payload)
            pending.replace(FACTSET_EARNINGS_ARCHIVE / f"{name}.{suffix}")
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)


def factset_earnings_outlook(pdf: bytes, source: str, published: date) -> dict:
    _, baseline = factset_quarter(published)
    year = published.year + 1
    try:
        recognized = subprocess.run(
            ["/usr/bin/swift", "-e", FACTSET_EARNINGS_OCR, "0", str(year)],
            input=pdf, capture_output=True, check=True, timeout=30,
        )
        payload = json.loads(recognized.stdout)
        rates = parse_factset_growth(payload, f"CY {year}", baseline)
        prose = " ".join(payload["prose"].split())
        period = f"{baseline:%B} {baseline.day}"
        revision = re.search(
            rf"Since (?:the end of the .{{0,22}} quarter \()?{period}\)?"
            r", [^.]*?(?:\d+\.\d%[^.]*?)?forward 12-month EPS estimate has "
            r"(increased|decreased) by (\d+(?:\.\d+)?)%",
            prose, re.IGNORECASE,
        )
        rows = tuple((label, *rates[key]) for key, label in FACTSET_EARNINGS_SECTORS.items()) if rates else ()
        change = (float(revision[2]) * (-1 if revision[1].lower() == "decreased" else 1)
                  if revision else None)
        return dict(published=published, baseline=baseline, year=year, source=source,
                    page=payload["page"], rows=rows, change=change)
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError):
        return {}


def load_factset_reports(today: date, outlook: dict | None = None) -> tuple[FactSetMarketContext | None, FactSetEarnings | None, bool]:
    archived = latest_factset_earnings(today)
    downloaded = fetch_factset_report(FACTSET_EARNINGS_INSIGHT)
    if downloaded is None:
        return None, archived, True
    pdf, source, cover = downloaded
    context = parse_factset_market_context(cover, today, source)
    if context is None or (archived and context.published < archived.published):
        return None, archived, True
    published = context.published
    if outlook is not None:
        outlook.update(factset_earnings_outlook(pdf, source, published))
    digest = sha256(pdf).hexdigest()
    if archived and archived.digest == digest:
        return context, archived, False
    if archived and published == archived.published:
        prior_version = FACTSET_EARNINGS_ARCHIVE / f"{published}-{digest}.json"
        if prior_version.is_file():
            return context, archived, True
    quarter, _ = factset_quarter(published)
    try:
        recognized = subprocess.run(
            ["/usr/bin/swift", "-e", FACTSET_EARNINGS_OCR, str(quarter), str(published.year)],
            input=pdf, capture_output=True, check=True, timeout=30,
        )
        report = parse_factset_earnings(json.loads(recognized.stdout), published, source, digest)
        if report:
            archive_factset_earnings(report, pdf)
            return context, report, False
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError):
        pass
    return context, archived, True


def diagnostic_columns(entries, *, show_labels=False, radio_group=None) -> str:
    values = [0, *(value for _, value, _, _ in entries)]
    low, high = min(values), max(values)
    span = high - low or 1
    columns = []
    for label, value, formatted, emphasis in entries:
        top = (high - max(value, 0)) / span * 100
        height = abs(value) / span * 100
        caption = (
            f'<strong>{formatted}</strong><span>{_esc(label)}</span>' if show_labels else ""
        )
        classes = "diagnostic-column emphasis" if emphasis else "diagnostic-column"
        plot = f'<span class="diagnostic-plot" aria-hidden="true"><i style="top:{top:.2f}%;height:{height:.2f}%"></i></span>'
        if radio_group:
            columns.append(f"""
          <label class="{classes} shiller-slot">
            <input type="radio" name="{_esc(radio_group)}" aria-label="{_esc(f'{label} · {formatted}')}">
            {plot}
            <span class="shiller-readout" aria-hidden="true">{_esc(label)} <strong>{_esc(formatted)}</strong></span>
          </label>""")
        else:
            columns.append(f'<div class="{classes}" title="{_esc(f"{label} · {formatted}")}">{plot}{caption}</div>')
    description = " · ".join(f"{label} {formatted}" for label, _, formatted, _ in entries)
    role = "radiogroup" if radio_group else "img"
    return f"""
      <div class="diagnostic-columns" role="{role}" aria-label="{_esc(radio_group or description)}"
           style="--column-count:{len(entries)};--column-zero:{high / span:.2%}">
        {''.join(columns)}
      </div>"""


def earnings_estimate_revision(previous_growth, latest_growth):
    # Both growth rates refer to the same year-ago earnings base.
    if previous_growth <= -100:
        return None
    return 100 * (latest_growth - previous_growth) / (100 + previous_growth)


def earnings_growth_table(rows, start, published, label) -> str:
    comparisons = []
    for name, base, latest in rows:
        change = earnings_estimate_revision(base, latest)
        tone = "risk" if change is not None and change < 0 else "neutral"
        value = f"{_es_decimal(f'{change:+.2f}')}%" if change is not None else "—"
        comparisons.append(
            f'<tr><th scope="row">{_esc(name)}</th><td>{_fmt_rate(base, 1)}</td>'
            f'<td>{_fmt_rate(latest, 1)}</td><td class="{tone}">{value}</td></tr>'
        )
    return f"""
        <table class="diagnostic-earnings-table" aria-label="{_esc(label)}">
          <thead><tr><th scope="col" rowspan="2">Sector</th>
          <th scope="colgroup" colspan="2">Crecimiento previsto</th><th scope="col" rowspan="2">Revisión</th></tr>
          <tr><th scope="col">{start:%d/%m}</th><th scope="col">{published:%d/%m}</th></tr></thead>
          <tbody>{''.join(comparisons)}</tbody>
        </table>"""


def diagnostic_earnings_outlook(outlook) -> str:
    if not outlook:
        return ""
    start, published = outlook["baseline"], outlook["published"]
    url = _esc(outlook["source"])
    annual = ""
    if outlook["rows"]:
        year = outlook["year"]
        table = earnings_growth_table(outlook["rows"], start, published, f"Crecimiento previsto de beneficios en {year} frente a {year - 1}")
        annual = f"""
        <details class="section-details earnings-detail" name="earnings-detail">
          <summary>Previsiones por sector · {year}</summary>
          <p class="diagnostic-caption">Beneficios de {year} frente a {year - 1}. <a href="{url}#page={outlook['page']}">FactSet</a> · {published:%d/%m/%Y}.</p>
          {table}
        </details>"""
    return annual


def diagnostic_earnings(generated_at, report, using_archive, outlook=None) -> str:
    if report is None or generated_at.date() < report.published:
        return '<article class="card diagnostic-signal" id="diagnostic-earnings"><header><h3>Beneficios esperados</h3><p class="diagnostic-takeaway">Sin informe verificado</p></header></article>'
    start, published = report.baseline, report.published
    index_name, base_growth, latest_growth = report.rows[0]
    revisions = report.revisions
    downgrades = sum(change < 0 for name, change in revisions.items() if name != index_name)
    if latest_growth > base_growth:
        takeaway = "Sube la previsión trimestral del S&P 500"
    elif latest_growth < base_growth:
        takeaway = "Baja la previsión trimestral del S&P 500"
    else:
        takeaway = "La previsión trimestral del S&P 500 se mantiene"
    url = _esc(f"{report.source}#page={report.page}")
    freshness_note = " · Último informe validado" if using_archive else ""
    if not using_archive and (generated_at.date() - published).days > FACTSET_EARNINGS_FRESH_DAYS:
        freshness_note = " · Referencia anterior"
    supplemental = diagnostic_earnings_outlook(outlook)
    table = earnings_growth_table(report.rows, start, published,
                                  f"Crecimiento previsto de beneficios en el {report.period} frente al mismo trimestre del año anterior")
    quarter_change = earnings_estimate_revision(base_growth, latest_growth)
    quarter_label = f"{report.quarter}T {published.year}"
    bars = []
    date_ranges = []
    if quarter_change is not None:
        bars.append((quarter_label, quarter_change, f"{_es_decimal(f'{quarter_change:+.2f}')}%", True))
        date_ranges.append(f'<a href="{url}" aria-label="FactSet · {quarter_label}, {start:%d/%m/%Y} a {published:%d/%m/%Y}">{start:%d/%m}–{published:%d/%m}</a>')
    forward_note = ""
    if outlook and outlook["change"] is not None:
        forward = outlook["change"]
        forecast_start, forecast_date = outlook["baseline"], outlook["published"]
        forecast_url = _esc(outlook["source"])
        bars.append(("Próximos 12 meses", forward, f"{_es_decimal(f'{forward:+.1f}')}%", False))
        date_ranges.append(
            f'<a href="{forecast_url}" aria-label="FactSet · Próximos 12 meses, {forecast_start:%d/%m/%Y} a {forecast_date:%d/%m/%Y}">{forecast_start:%d/%m}–{forecast_date:%d/%m}</a>'
        )
        forward_note = '<p class="diagnostic-caption earnings-window">La ventana de 12 meses avanza con cada informe.</p>'
        if quarter_change is not None:
            if quarter_change > 0 and forward > 0:
                takeaway = "Suben las dos previsiones del S&P 500"
            elif quarter_change < 0 and forward < 0:
                takeaway = "Bajan las dos previsiones del S&P 500"
            elif quarter_change * forward < 0:
                takeaway = "Las dos previsiones se mueven en direcciones distintas"
    periods = "".join(date_ranges)
    chart = (
        '<div class="diagnostic-overview earnings-overview"><p class="diagnostic-caption">Cuánto cambió el beneficio previsto</p></div>'
        '<div class="diagnostic-earnings-chart">'
        f'{diagnostic_columns(bars, show_labels=True)}'
        f'<div class="earnings-chart-dates" style="--column-count:{len(bars)}">{periods}</div></div>'
        if bars else ""
    )
    fingerprint = sha256((json.dumps(report.rows) + supplemental + json.dumps(outlook, default=str, sort_keys=True)).encode()).hexdigest()
    return f"""
    <article class="card diagnostic-signal" id="diagnostic-earnings"
             data-report="{published.isoformat()}" data-baseline="{start.isoformat()}"
             data-quarter="{published.year}-Q{report.quarter}" data-revisions="{fingerprint}">
      <header>
        <h3>Beneficios esperados</h3>
        <p class="diagnostic-takeaway">{_esc(takeaway)}.</p>
      </header>
      {chart}
      <footer class="diagnostic-chart-footer">
        {forward_note}
        <div class="earnings-detail-list">
          <details class="section-details earnings-detail" name="earnings-detail">
            <summary>Revisiones por sector · {quarter_label}</summary>
            <p class="diagnostic-caption">{downgrades} de 11 sectores con recortes. <a href="{url}">FactSet</a> · {published:%d/%m/%Y}{freshness_note}.</p>
            {table}
          </details>
          {supplemental}
        </div>
      </footer>
    </article>"""


def diagnostic_sectors(sectors) -> str:
    if not sectors:
        return '<article class="card diagnostic-signal"><header><h3>Rentabilidad sectorial</h3><p class="diagnostic-takeaway">Desglose sectorial no disponible</p></header></article>'
    rows = sectors["rows"]
    falling, top, share, _ = sector_pressure(rows)
    if falling * 2 > len(rows) and len(top) == 2 and share > 0.5:
        names = " y ".join(row["label"] for row in top)
        takeaway = f"{names} concentran el {_fmt_pct(share)} del lastre sectorial."
    elif falling * 2 > len(rows):
        takeaway = "La mayoría de los sectores baja en el período."
    elif falling:
        takeaway = "Las caídas se limitan a una parte de los sectores."
    else:
        takeaway = "Ningún sector baja en el período."
    leaders = {row["label"] for row in top}
    columns = [(row["label"], row["move_20"], _fmt_pct(row["move_20"], 2), row["label"] in leaders) for row in rows]
    return f"""
    <article class="card diagnostic-signal">
      <header>
        <h3>Rentabilidad sectorial</h3>
        <p class="diagnostic-takeaway">{_esc(takeaway)}</p>
      </header>
      {diagnostic_columns(columns, radio_group="Rentabilidad por sector en 20 sesiones")}
      <footer class="diagnostic-chart-footer">
        <p class="diagnostic-caption">20 sesiones · {sectors['date']:%d/%m/%Y}</p>
        <a href="#sectores">Ver detalle sectorial →</a>
      </footer>
    </article>"""


def credit_spread_change(series, sessions):
    if len(series) <= sessions:
        return None
    return round((series[-1][1] - series[-sessions - 1][1]) * 100)


def diagnostic_credit_takeaway(five, twenty):
    def movement(pair):
        if min(pair) > 0:
            return "suben ambas primas"
        if max(pair) < 0:
            return "bajan ambas primas"
        if min(pair) < 0 < max(pair):
            return "las primas van en direcciones opuestas"
        if not any(pair):
            return "las dos primas se mantienen"
        return "solo cambia una de las dos primas"

    if twenty is not None and five is not None:
        return f"A 20 sesiones {movement(twenty)}; a 5, {movement(five)}."
    if twenty is not None:
        return f"A 20 sesiones {movement(twenty)}."
    if five is not None:
        return f"A 5 sesiones {movement(five)}."
    return "No hay una ventana común para comparar ambas primas."


def diagnostic_credit(spreads, aligned_changes=None, aligned_end=None) -> str:
    series_by_risk = [spreads.get(series_id) or [] for series_id in FRED_CREDIT_SERIES]
    same_market_window = aligned_changes is not None and all(
        series and series[-1][0] == aligned_end for series in series_by_risk
    )

    def comparable_changes(sessions):
        if all(len(series) > sessions for series in series_by_risk) and len({
            (series[-sessions - 1][0], series[-1][0]) for series in series_by_risk
        }) == 1:
            return [credit_spread_change(series, sessions) for series in series_by_risk]
        return None

    takeaway = diagnostic_credit_takeaway(
        comparable_changes(5), aligned_changes if same_market_window else comparable_changes(20)
    )
    note = "Las 20 sesiones coinciden con el S&P 500." if same_market_window else "Ventanas propias del crédito."

    def bar(value, sessions):
        label = "—" if value is None else f"{value:+d}" if value else "0"
        return f"""
        <div class="credit-bar-row" data-window="{sessions}">
          <span class="diagnostic-plot" aria-hidden="true"><i></i></span>
          <strong class="{'credit-wider' if value is not None and value > 0 else ''}"
                  aria-label="Cambio en {sessions} sesiones: {label} puntos básicos">{label}</strong>
          <span>{sessions} ses.</span>
        </div>"""

    cards = []
    for index, (series_id, label) in enumerate(FRED_CREDIT_SERIES.items()):
        series = spreads.get(series_id) or []
        short_label = "Mayor riesgo" if series_id == "BAMLH0A0HYM2" else "Menor riesgo"
        source = f'<a href="https://fred.stlouisfed.org/series/{series_id}" title="{label}">{short_label}</a>'
        if not series:
            cards.append(f'<div class="credit-reading" data-credit-series="{series_id}">{source}<p>Sin dato</p></div>')
            continue
        day, level = series[-1]
        five, twenty = credit_spread_change(series, 5), credit_spread_change(series, 20)
        chart_twenty = aligned_changes[index] if same_market_window else twenty
        cards.append(f"""
        <div class="credit-reading" data-credit-series="{series_id}"
             data-change-5="{five if five is not None else ''}" data-change-20="{twenty if twenty is not None else ''}"
             data-chart-change-20="{chart_twenty if chart_twenty is not None else ''}">
          <div class="credit-reading-title">
            {source}<span><strong class="credit-level">{_fmt_num(level * 100, 0)}</strong> pb</span>
          </div>
          <div class="credit-series-chart">
            <div class="credit-columns">{bar(five, 5)}{bar(chart_twenty, 20)}</div>
            <time datetime="{day.isoformat()}">{day:%d/%m/%Y}</time>
          </div>
        </div>""")
    return f"""
    <section class="card diagnostic-signal diagnostic-credit" aria-labelledby="diagnostic-credit-heading">
      <header>
        <h3 id="diagnostic-credit-heading">Prima de crédito</h3>
        <p class="diagnostic-takeaway">{_esc(takeaway)}</p>
      </header>
      <div class="credit-readings">{''.join(cards)}</div>
      <script>
        (() => {{
          const chart = document.currentScript.previousElementSibling;
          const rows = [...chart.querySelectorAll(".credit-bar-row")];
          const values = rows.map(row => row.closest(".credit-reading").getAttribute(
            row.dataset.window === "20" ? "data-chart-change-20" : "data-change-5"));
          const numbers = values.filter(value => value !== "").map(Number);
          const low = Math.min(0, ...numbers);
          const high = Math.max(0, ...numbers);
          const span = high - low || 1;
          chart.style.setProperty("--column-zero", high / span * 100 + "%");
          rows.forEach((row, i) => {{
            if (values[i] === "") return;
            const value = Number(values[i]);
            const bar = row.querySelector("i");
            bar.style.top = (high - Math.max(0, value)) / span * 100 + "%";
            bar.style.height = Math.abs(value) / span * 100 + "%";
          }});
        }})();
      </script>
      <footer class="diagnostic-chart-footer">
        <p class="credit-note">Prima frente a deuda pública de EE. UU. · Cambios en puntos básicos. {_esc(note)}</p>
      </footer>
    </section>"""


def diagnostic_aligned_credit(spreads, sessions):
    changes = []
    for series_id in FRED_CREDIT_SERIES:
        observations = dict(spreads.get(series_id) or ())
        if any(day not in observations for day in sessions):
            return None
        changes.append(round((observations[sessions[-1]] - observations[sessions[0]]) * 100))
    return changes


def diagnostic_window_label(start, end):
    fmt = "%d/%m" if start.year == end.year else "%d/%m/%y"
    return f"20 sesiones · {start:{fmt}}–{end:{fmt}}"


def diagnostic_fact(label, value, description, period):
    return f"""
    <article class="diagnostic-fact">
      <h4 class="diagnostic-fact-label">{_esc(label)}</h4>
      <strong class="diagnostic-fact-value">{_esc(value)}</strong>
      <p>{_esc(description)}</p>
      <small>{_esc(period)}</small>
    </article>"""


def market_diagnosis(data, generated_at) -> str:
    market = data.get("daily_sp500")
    sectors = data.get("sectors")
    spreads = data.get("credit_spreads", {})
    earnings = data.get("factset_earnings")
    checked_on = generated_at.date()
    reference_day = sp500_reference_day(generated_at)
    closes = {day: value for day, value in market["closes"].items() if day <= reference_day} if market else {}
    sessions = sorted(closes)[-21:]
    title = "Mercado · 20 sesiones"
    close_label = "Sin ventana confirmada"
    window = "FRED"
    market_value = "Sin dato"
    credit = None

    if len(sessions) == 21:
        start, end = sessions[0], sessions[-1]
        change = closes[end] / closes[start] - 1
        market_value = _es_decimal(f"{change:+.2%}")
        close_label = f"Cierre FRED · {end:%d/%m/%Y}"
        window = diagnostic_window_label(start, end)
        credit = diagnostic_aligned_credit(spreads, sessions)
        if sectors and (sectors["start_20"], sectors["date"]) == (start, end) and change < 0:
            rows = sectors["rows"]
            falling, top, share, _ = sector_pressure(rows)
            title = "Caída extendida" if falling * 2 > len(rows) else "Caída en una minoría de sectores"
            if len(top) == 2 and share > 0.5:
                title += " · impacto concentrado"

    index_fact = diagnostic_fact("S&P 500", market_value, "Variación acumulada", window)
    if sectors:
        count = sum(row["move_20"] < 0 for row in sectors["rows"])
        sectors_fact = diagnostic_fact("Sectores", f"{count} de {len(sectors['rows'])}",
                                       "Sectores a la baja",
                                       diagnostic_window_label(sectors["start_20"], sectors["date"]))
    else:
        sectors_fact = diagnostic_fact("Sectores", "Sin dato", "Desglose sectorial no disponible", "State Street")

    if earnings and earnings.published <= checked_on:
        _, initial_growth, latest_growth = earnings.rows[0]
        earnings_fact = diagnostic_fact(
            "Beneficios estimados", f"{_fmt_rate(initial_growth, 1)} → {_fmt_rate(latest_growth, 1)}",
            f"Crecimiento interanual esperado · {earnings.quarter}T {earnings.published.year}",
            f"FactSet · {earnings.baseline:%d/%m}–{earnings.published:%d/%m}",
        )
    else:
        earnings_fact = diagnostic_fact("Beneficios estimados", "Sin dato", "Sin revisión verificada", "FactSet")

    valuation = data.get("forward_valuation")
    if valuation and valuation[0] <= checked_on:
        reported, multiple, average = valuation
        valuation_fact = diagnostic_fact("Valoración", _fmt_multiple(multiple),
                                         f"PER a 12 meses · Media de 10 años: {_fmt_multiple(average)}",
                                         f"FactSet · {reported:%d/%m/%Y}")
    else:
        valuation_fact = diagnostic_fact("Valoración", "Sin dato", "PER esperado a 12 meses", "FactSet")

    if credit is None:
        credit_fact = diagnostic_fact("Prima de crédito", "Sin dato comparable", "Faltan datos para la misma ventana",
                                      window if len(sessions) == 21 else "ICE BofA vía FRED")
    else:
        high, grade = credit
        credit_fact = f"""
        <article class="diagnostic-fact">
          <h4 class="diagnostic-fact-label">Prima de crédito</h4>
          <dl class="diagnostic-credit-pair">
            <div><dt>Mayor riesgo</dt><dd class="diagnostic-fact-value">{high:+d} pb</dd></div>
            <div><dt>Menor riesgo</dt><dd class="diagnostic-fact-value">{grade:+d} pb</dd></div>
          </dl>
          <small>{_esc(window)}</small>
        </article>"""

    return f"""
    <header class="diagnostic-lead" id="lectura-mercado">
      <h3>{_esc(title)}</h3>
      <span>{_esc(close_label)}</span>
    </header>
    <div class="diagnostic-narrative">
      <div class="diagnostic-fact-list">
        {index_fact}
        {sectors_fact}
        {earnings_fact}
        {valuation_fact}
        {credit_fact}
      </div>
    </div>
    <div class="diagnostic-grid">
      {diagnostic_sectors(sectors)}
      {diagnostic_earnings(generated_at, earnings, data.get("factset_earnings_using_archive", False), data.get("factset_outlook"))}
      {diagnostic_credit(spreads, credit, sessions[-1] if credit is not None else None)}
    </div>
    """


def capacity_source_dates(today: date) -> dict[str, date]:
    try:
        target_bytes = CAPACITY_FACTS_PATH.read_bytes()
    except OSError:
        return {}
    fingerprint = sha256(target_bytes).hexdigest()
    dates = {}
    try:
        cached = json.loads(CAPACITY_DATES_CACHE.read_text())
        if cached["workbook_sha256"] == fingerprint:
            dates = {name: date.fromisoformat(value) for name, value in cached["source_dates"].items()}
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        pass
    verified = {}
    try:
        with ExitStack() as stack:
            target = stack.enter_context(closing(load_workbook(BytesIO(target_bytes), read_only=True)))
            saved = stack.enter_context(closing(load_workbook(BytesIO(target_bytes), read_only=True, data_only=True)))
            for name, plan in (("AMS", plan_ams), ("AML", plan_aml)):
                try:
                    with closing(load_workbook(BytesIO(CAPACITY_SOURCES[name].read_bytes()), read_only=True, data_only=True)) as source:
                        source_date, sheets = plan(source, target, saved, today)
                    if all(isclose(float(saved[sheet][cell].value), value, abs_tol=1e-8, rel_tol=1e-14)
                           for sheet, cells in sheets.items() for cell, value in cells.items()):
                        verified[name] = source_date
                except (OSError, ValueError, TypeError, KeyError, BadZipFile):
                    continue
    except (OSError, ValueError, BadZipFile):
        return {}
    if not verified:
        return dates

    updated = {**dates, **verified}
    if updated != dates:
        pending = None
        try:
            CAPACITY_DATES_CACHE.parent.mkdir(parents=True, exist_ok=True)
            content = {"workbook_sha256": fingerprint, "source_dates": {
                name: saved_date.isoformat() for name, saved_date in updated.items()
            }}
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=CAPACITY_DATES_CACHE.parent, delete=False) as handle:
                pending = Path(handle.name)
                json.dump(content, handle)
            pending.replace(CAPACITY_DATES_CACHE)
        except OSError:
            if pending is not None:
                pending.unlink(missing_ok=True)
    return updated


def dashboard_source_dates(market, cboe, patrimonios, dates, generated_at) -> str:
    def time_tag(day):
        return (
            f'<time datetime="{day.isoformat()}">{day:%d/%m/%Y}</time>'
            if day is not None else "Fecha sin verificar"
        )

    market_date = "Sin cierre disponible"
    if market:
        provisional, _ = sp500_provisional_close(market, cboe, sp500_reference_day(generated_at))
        market_date = (
            f'{time_tag(provisional[0])}* <small>Cboe · provisional</small>'
            if provisional else f'{time_tag(market["latest"])} <small>FRED</small>'
        )
    patrimonio_dates = "".join(
        f'<div data-date-source="{name.lower()}"><dt>{name}</dt><dd>{time_tag(dates.get(name) if name in patrimonios else None)}</dd></div>'
        for name in ("AMS", "AML")
    )
    return f"""
    <dl class="dashboard-source-dates" aria-label="Fechas de los datos">
      <div data-date-source="sp500"><dt>S&amp;P 500</dt><dd>{market_date}</dd></div>
      {patrimonio_dates}
    </dl>"""


def thesis_growth(data, today: date) -> str:
    report = data.get("factset_earnings")
    if report is None or report.published > today:
        return '<p class="thesis-meta">Previsión de FactSet no disponible.</p>'
    _, previous, latest = report.rows[0]
    revision = latest - previous
    change = f"{_es_decimal(f'{revision:+.1f}')} pp" if revision else "Sin cambios"
    archived = " · Último informe validado" if data.get("factset_earnings_using_archive") else ""
    source = _esc(f"{report.source}#page={report.page}")
    return f"""
    <p class="thesis-label">Crecimiento interanual previsto · {report.quarter}T {report.published.year}</p>
    <p class="thesis-value">{_fmt_rate(latest, 1)}</p>
    <p class="thesis-meta">Revisión desde el {report.baseline:%d/%m}: <strong>{change}</strong></p>
    <p class="thesis-meta"><a href="{source}">FactSet</a> ·
      <time datetime="{report.published.isoformat()}">{report.published:%d/%m/%Y}</time>{archived}</p>
    """


def thesis_price(data, today: date) -> str:
    forward = data.get("forward_valuation")
    forward_html = '<p class="thesis-meta">PER forward no disponible.</p>'
    if forward is not None and forward[0] <= today:
        published, multiple, average = forward
        comparison = f" · Media a 10 años: {_fmt_multiple(average)}" if average is not None else ""
        forward_html = f"""
        <p class="thesis-label">PER esperado · próximos 12 meses</p>
        <p class="thesis-value">{_fmt_multiple(multiple)}</p>
        <p class="thesis-meta"><a href="{FACTSET_EARNINGS_INSIGHT}">FactSet</a> ·
          <time datetime="{published.isoformat()}">{published:%d/%m/%Y}</time>{comparison}</p>"""

    snapshot = data.get("snapshot")
    context = snapshot.context if snapshot else None
    cape = context.cape if context else None
    cape_html = '<p class="thesis-meta">CAPE Shiller no disponible.</p>'
    if cape is not None and isfinite(cape):
        mean = data["market_context"]["cape"][0]
        comparison = f" · Media de la serie: {_fmt_num(mean)}" if isfinite(mean) else ""
        price_date = data.get("cape_price_date")
        provisional = f" · Provisional, precio del {price_date:%d/%m}" if price_date else ""
        cape_html = f"""
        <div class="thesis-indicator-line"><h4>CAPE Shiller</h4><strong>{_fmt_num(cape)}</strong></div>
        <p class="thesis-meta"><a href="#historico">Shiller</a> · {_fmt_shiller_date(snapshot.date)}{comparison}{provisional}</p>"""
    return f"""
    {forward_html}
    <div class="thesis-indicator">{cape_html}</div>
    <p class="thesis-meta">CAPE frente al resto del mundo: pendiente.</p>
    """


def thesis_section(data, generated_at, valuation_card) -> str:
    return f"""
    <section id="tesis" class="sop-level" aria-labelledby="thesis-heading">
      <div class="level-heading"><span aria-hidden="true">03</span><h2 id="thesis-heading">Tesis del S&amp;P 500</h2></div>
      <div class="thesis-grid">
        <section class="thesis-panel">
          <h3>¿Crece?</h3>
          {thesis_growth(data, generated_at.date())}
          <p class="thesis-meta">Beneficio trimestral realizado: pendiente de una serie verificada.</p>
          <a class="thesis-link" href="#diagnostic-earnings">Revisiones de beneficios</a>
        </section>
        <section class="thesis-panel">
          <h3>¿Sigue liderando?</h3>
          <p class="thesis-label">Concentración bursátil · MSCI</p>
          {msci_concentration_card(data)}
        </section>
        <section class="thesis-panel">
          <h3>¿A qué precio?</h3>
          {thesis_price(data, generated_at.date())}
        </section>
      </div>
      <details class="diagnostic-detail thesis-valuation">
        <summary>Histórico de valoración <span>PER histórico y esperado</span></summary>
        <div id="valoracion" class="diagnostic-detail-body">{valuation_card}</div>
      </details>
    </section>
    """


def render_html(data: dict) -> str:

    market_daily = data.get("daily_sp500")
    generated_at = (data.get("generated_at") or datetime.now()).astimezone(ZoneInfo("Europe/Madrid"))
    refresh_warnings = data.get("capacity_refresh_warnings", {})
    source_dates = dashboard_source_dates(
        market_daily, data.get("cboe_sp500"), data.get("patrimonios", {}),
        data.get("capacity_source_dates", {}), generated_at,
    )
    daily_card = daily_sp500_card(market_daily, generated_at, data.get("cboe_sp500"))
    diagnostic = market_diagnosis(data, generated_at)
    valuation_months = data.get("valuation_months") or pe_month_window(date.today())
    forward_card = sp500_forward_pe_card(
        data.get("forward_valuation"), valuation_months, data.get("forward_history"),
    )
    trailing_card = (
        sp500_pe_card(market_daily, data.get("shiller_valuation"), valuation_months)
        if market_daily is not None else
        '<article class="shiller-kpi"><h3>PER histórico · 12 meses</h3><p>Último cierre de FRED no disponible.</p></article>'
    )
    valuation_card = _card(
        "Valoración del S&P 500",
        f'<div class="daily-kpi-grid pe-grid">{trailing_card}{forward_card}</div>'
        f'<p class="panel-caption">{PE_CHART_MONTHS} meses · Pasa el cursor o toca un punto para consultar su valor.</p>',
    )
    exchange_card = eur_usd_card(data.get("eur_usd", []))
    risk_card = risk_market_card(data)
    sector_card = sectors_card(data.get("sectors"), (market_daily or {}).get("closes", {}))
    thesis = thesis_section(data, generated_at, valuation_card)
    if not data.get("shiller_available"):
        return dashboard_page(
            daily_card, exchange_card, risk_card, sector_card, thesis,
            _card("Histórico mensual · Shiller", "<p>Datos de Shiller no disponibles.</p>"),
            _card("Situación patrimonial", "<p>Evaluación no disponible sin Shiller.</p>"),
            "", generated_at, diagnostic, source_dates,
        )

    snapshot = data["snapshot"]
    evidence = data["evidence"]
    episode = data["current_episode"]
    ctx = snapshot.context

    data_date = _fmt_shiller_date(snapshot.date)

    porque = build_porque_rows(data)

    # ---- Por qué no se actúa (una línea por variable) ----

    def _rows_table(rows):
        trs = "".join(
            f'<tr><td>{_esc(r["label"])}</td><td>{_pill(r["value"], r["color"])}</td></tr>'
            for r in rows
        )
        return f"<table>{trs}</table>"

    if not porque["mixed"]:
        porque_body = _rows_table(porque["rows"])
    else:
        blocks = ""
        for name, info in porque["per_patrimonio"].items():
            blocks += f'<h3>{_esc(name)}</h3>{_rows_table(info["rows"])}'
        porque_body = blocks

    if not data["personal_capacity_available"]:
        patrimonio_body = "<p>Datos de capacidad patrimonial no disponibles.</p>"
    else:
        profiles = "".join(patrimonio_card_html(name, profile, episode is not None,
                                               refresh_warning=refresh_warnings.get(name))
                           for name, profile in data["patrimonios"].items())
        patrimonio_body = f'<div class="liquidity-grid">{profiles}</div>'

    patrimonio_body += f'<details class="section-details"><summary>Factores de la evaluación patrimonial</summary>{porque_body}</details>'
    patrimonio_card = _card("Situación patrimonial", patrimonio_body)

    # ---- Datos de mercado, con contexto histórico ----

    cape_mean, cape_std = data["market_context"]["cape"]
    inflation_mean, inflation_std = data["market_context"]["inflation"]
    rate_mean, rate_std = data["market_context"]["interest_rate"]

    recent_cape_mean, _ = data["market_context_recent"]["cape"]
    recent_inflation_mean, _ = data["market_context_recent"]["inflation"]
    recent_rate_mean, _ = data["market_context_recent"]["interest_rate"]

    cape_value = ctx.cape if ctx else None
    inflation_value = ctx.inflation if ctx else None
    rate_value = ctx.interest_rate if ctx else None

    monthly = data["market_monthly"]
    periods = "Media histórica", f"Media · {RECENT_WINDOW_YEARS} años"
    metrics = (
        ("CAPE Shiller", "CAPE", cape_value, _fmt_num,
         zip(periods, (cape_mean, recent_cape_mean))),
        ("Inflación interanual", "InflationRate1Y", inflation_value, _fmt_pct,
         zip(periods, (inflation_mean, recent_inflation_mean))),
        ("Bono de EE. UU. a 10 años", "Rate GS10", rate_value, _fmt_rate,
         zip(periods, (rate_mean, recent_rate_mean))),
    )
    cape_price_date = data.get("cape_price_date")
    cape_note = f"Provisional · precio del {cape_price_date:%d/%m}" if cape_price_date else ""
    kpis = "".join(
        market_kpi(title, value, formatter, monthly["Date"], monthly[column], references,
                   subtitle=cape_note if column == "CAPE" else "")
        for title, column, value, formatter, references in metrics
    )
    market_body = f"""
    <div class="shiller-toolbar">
      <p>Observación mensual <strong>{data_date}</strong></p>
      <a href="shiller_dashboard.html">Ver panorama histórico <span aria-hidden="true">→</span></a>
    </div>
    <div class="shiller-grid">{kpis}</div>
    <p class="shiller-caption">Pasa el cursor o toca una barra para ver el mes y el valor. Cada gráfico tiene su propia escala.</p>
    """

    # ---- Evidencia histórica ----

    # RE-DASH.1.11 -- four scalar indicators as a stat strip, not a
    # cramped key/value table: the McKinsey/Bain-style pattern for a
    # small set of headline numbers is a horizontal tile row, not a
    # two-column list. Methodology note moved below the numbers per
    # Armando's explicit instruction -- indicators first, explanation
    # as a de-emphasized caption after, not before.
    evidence_body = f"""
    <div class="stat-strip">
      <div class="stat"><div class="stat-value">{evidence.return_count}</div><div class="stat-label">Episodios con retorno observado</div></div>
      <div class="stat"><div class="stat-value">{_fmt_pct(evidence.median_return)}</div><div class="stat-label">Retorno mediano posterior anualizado real</div></div>
      <div class="stat"><div class="stat-value">{_fmt_pct(evidence.worst_return)}</div><div class="stat-label">Peor caso observado</div></div>
      <div class="stat"><div class="stat-value">{_fmt_pct(evidence.best_return)}</div><div class="stat-label">Mejor caso observado</div></div>
    </div>
    <p class="note">Qué mira este bloque: compara las condiciones actuales del mercado -- incluida
    la ausencia de caída -- con caídas históricas, a la vez en varias dimensiones
    (magnitud, duración, velocidad, valoración, tendencia previa, volatilidad), y
    selecciona las más parecidas en conjunto. Observa qué retorno tuvieron los
    {evidence.horizon_years} años siguientes al fondo -- el punto más bajo -- de
    cada una de esas caídas.</p>
    <p class="caveat">La similitud en conjunto puede coexistir con un CAPE fuera del rango
    comparable. La validez predictiva sigue sin demostrarse.</p>
    """

    market_body += f'<details class="section-details"><summary>Evidencia de episodios históricos</summary>{evidence_body}</details>'
    market_card = _card("Histórico mensual · Shiller", market_body)

    # ---- Detalle técnico (colapsado) ----

    gates_rows = f"""
    <tr><td>Evidence Quality</td><td>{_esc(data['eq_result'].state)}</td><td>{_esc('; '.join(data['eq_result'].explanations))}</td></tr>
    <tr><td>Regime Comparability</td><td>{_esc(data['regime_result'].state)}</td><td>{_esc('; '.join(data['regime_result'].explanations))}</td></tr>
    """
    if data["personal_capacity_available"]:
        for name, p in data["patrimonios"].items():
            if name in refresh_warnings:
                continue
            pc = p["personal_capacity"]
            gates_rows += f"<tr><td>Personal Capacity Facts -- {_esc(name)}</td><td>{_esc(pc.state)}</td><td>{_esc('; '.join(pc.explanations))}</td></tr>"

    technical_patrimonios = ""
    if data["personal_capacity_available"]:
        for name, p in data["patrimonios"].items():
            if name in refresh_warnings:
                continue
            combined = p["combined"]
            ha = p["human_approval"]
            dp = p["dry_powder"]
            ha_raw = "n/a" if ha is None else (
                f"state={ha.state} effective={ha.effective_posture_ceiling} "
                f"blocked={ha.blocked} authorizes_90={ha.authorizes_dry_powder_ceiling_90}"
            )
            dp_raw = "n/a" if dp is None else f"status={dp.status} authorized_amount={dp.authorized_amount}"
            # RE-DASH.1.13 -- suelo/techo absolute figures kept
            # traceable here since the main "Estado por patrimonio"
            # view now shows them as a bar (position + exceso/déficit
            # caption) rather than as literal numbers, per Armando's
            # "más limpio y visual" request. Nothing is dropped, only
            # relocated to the appendix a reader can still open.
            technical_patrimonios += f"""
            <div class="patrimonio-block">
              <h3>{_esc(name)}</h3>
              <table>
                <tr><td>Postura combinada (gate_combination.min())</td><td>{_esc(combined.posture_ceiling)}</td></tr>
                <tr><td>Explicaciones crudas</td><td>{_esc('; '.join(combined.explanations))}</td></tr>
                <tr><td>Human Approval (raw)</td><td>{_esc(ha_raw)}</td></tr>
                <tr><td>Dry Powder (raw)</td><td>{_esc(dp_raw)}</td></tr>
                <tr><td>Suelo / techo de liquidez</td><td>{_fmt_amount(p['liquidity_floor'])} € / {_fmt_amount(p['liquidity_ceiling'])} €</td></tr>
              </table>
            </div>
            """

    technical_body = f"""
    <p class="note">Techo de mercado (Evidence Quality + Regime Comparability, sin Personal Capacity --
    market-wide by design, RE-043.1): {_esc(data['market_ceiling'].posture_ceiling)}</p>
    <table><tr><th>Gate</th><th>Estado interno</th><th>Explicación cruda</th></tr>{gates_rows}</table>
    {technical_patrimonios}
    <table>
      <tr><td>Snapshot.price (Shiller Price.1 -- índice total return real, serie técnica, no es el nivel del S&amp;P 500 de prensa)</td><td>{_fmt_num(snapshot.price, 4)}</td></tr>
      <tr><td>Evidence.return_count</td><td>{evidence.return_count}</td></tr>
      <tr><td>predictive_validation_status</td><td>{_esc(data['predictive_validation_status'])}</td></tr>
      <tr><td>CAPE histórico (media / desv. típica)</td><td>{_fmt_num(cape_mean, 2)} / {_fmt_num(cape_std, 2)}</td></tr>
      <tr><td>Inflación histórica (media / desv. típica)</td><td>{_fmt_pct(inflation_mean, 2)} / {_fmt_pct(inflation_std, 2)}</td></tr>
      <tr><td>Tipo 10a histórico (media / desv. típica)</td><td>{_fmt_rate(rate_mean)} / {_fmt_rate(rate_std)}</td></tr>
    </table>
    """

    technical_card = f'<details class="card"><summary>Detalle técnico</summary>{technical_body}</details>'
    return dashboard_page(daily_card, exchange_card, risk_card, sector_card, thesis,
                          market_card, patrimonio_card, technical_card, generated_at, diagnostic, source_dates)


def dashboard_page(daily_card, exchange_card, risk_card, sector_card, thesis,
                   market_card, patrimonio_card, technical_card, generated_at, diagnostic, source_dates) -> str:
    style = """
    <style>
      /* RE-DASH.1.12 -- explicit base size: without it, any element
         with no size rule of its own (ul/li, bare <p>) falls back to
         the browser default (16px) while every other component here
         is explicitly set to 14-15px, so it looked like a second
         typeface had snuck in. One base size, everything else already
         overrides it deliberately (h1, headline-action, etc.). */
      :root { --ink:#192e3d; --muted:#506577; --line:#dce6ee; --panel:#fff; --brand:#245d80; --navy:#112c3f; }
      *, *::before, *::after { box-sizing:border-box; }
      body { font-family:-apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; font-size:0.9rem; background:#eef3f7; color:var(--ink); margin:0; line-height:1.5; }
      a { color:var(--brand); text-underline-offset:0.15em; }
      a:focus-visible, summary:focus-visible { outline:2px solid #347ba5; outline-offset:3px; }
      .dashboard-shell { width:min(1250px,100%); margin-inline:auto; padding-inline:clamp(0.7rem,3vw,2rem); }
      .dashboard-header { background:var(--navy); color:#f8fcff; }
      .dashboard-heading { display:flex; align-items:flex-end; justify-content:space-between; flex-wrap:wrap; gap:0.45rem 1rem; padding:clamp(1.05rem,3vw,2rem) 0 0.95rem; }
      .dashboard-heading h1 { margin:0; font-size:clamp(1.75rem,4vw,2.85rem); font-weight:720; letter-spacing:-0.055em; line-height:1.05; }
      .dashboard-heading h1 span { color:#a5cddd; font-size:0.62em; letter-spacing:0.015em; }
      .dashboard-heading p { margin:0; color:#c0d3de; font-size:0.75rem; }
      .dashboard-heading time { color:#fff; font-variant-numeric:tabular-nums; }
      .dashboard-source-dates { display:flex; flex-wrap:wrap; gap:0.35rem 1.2rem; margin:0; padding:0.55rem 0 0.75rem; border-top:1px solid #ffffff24; font-size:0.77rem; }
      .dashboard-source-dates > div { display:flex; flex-wrap:wrap; align-items:baseline; gap:0.1rem 0.38rem; }
      .dashboard-source-dates dt, .dashboard-source-dates small { color:#bcd3e0; }
      .dashboard-source-dates dd { margin:0; font-variant-numeric:tabular-nums; }
      .dashboard-nav { position:sticky; top:0; z-index:10; background:#fff; border-bottom:1px solid #cbdce7; }
      .dashboard-nav .dashboard-shell { display:flex; align-items:center; gap:clamp(0.25rem,2vw,1.25rem); }
      .dashboard-nav a { color:var(--muted); padding:0.65rem clamp(0.15rem,1vw,0.65rem) 0.55rem; border-bottom:3px solid transparent; font-size:clamp(0.72rem,2.25vw,0.86rem); font-weight:650; line-height:1.15; text-align:center; text-decoration:none; }
      .dashboard-nav a:hover { color:var(--brand); }
      .dashboard-nav a[aria-current] { color:#173449; border-color:#397494; background:#edf4f8; }
      main.dashboard-shell { padding-block:clamp(0.8rem,2vw,1.5rem) 2.5rem; }
      main [id] { scroll-margin-top:3.75rem; }
      .sp500-peak-caption { margin:0.25rem 0 0; font-size:0.71rem; }
      .brief-market-review { margin:0.65rem 0; padding:0.7rem 0.85rem; border:1px solid #e6b9b8; border-left:4px solid #b65359; border-radius:0.5rem; background:#fdf2f1; color:#752d31; }
      .brief-market-review p { margin:0.22rem 0 0; font-size:0.84rem; }
      .sp500-provisional-marker { margin-left:0.1em; font-size:0.55em; }
      .sp500-source-note { margin:0.45rem 0 0; }
      .sop-level + .sop-level { margin-top:2.15rem; }
      .level-heading { display:flex; align-items:center; gap:0.65rem; margin:0 0 0.85rem; padding-bottom:0.55rem; border-bottom:1px solid #b5cbd8; }
      .level-heading span { flex:none; color:#315d77; font-size:0.81rem; font-weight:720; font-variant-numeric:tabular-nums; }
      .level-heading h2 { margin:0; font-size:clamp(1.45rem,3vw,2rem); color:#173449; line-height:1.1; letter-spacing:-0.035em; }
      .diagnostic-lead { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:0.65rem 1.25rem; padding:clamp(1rem,3vw,1.85rem); border-radius:0.85rem 0.85rem 0 0; background:#173b51; color:#fff; }
      .diagnostic-lead h3 { margin:0; font-size:clamp(1.55rem,3.8vw,2.65rem); line-height:1.12; letter-spacing:-0.04em; text-wrap:balance; }
      .diagnostic-lead > span { color:#e7f2f8; padding:0.25rem 0.6rem; border:1px solid #64869a; border-radius:1rem; font-size:0.74rem; white-space:nowrap; }
      .diagnostic-narrative { padding:clamp(0.85rem,2.3vw,1.45rem); margin-bottom:0.85rem; background:#fff; border:1px solid var(--line); border-top:0; border-radius:0 0 0.85rem 0.85rem; }
      .diagnostic-fact-list { display:grid; grid-template-columns:repeat(5,minmax(0,1fr)); gap:0.6rem; }
      .diagnostic-fact { display:flex; flex-direction:column; min-width:0; padding:0.75rem 0.85rem; background:#f4f8fa; border:1px solid var(--line); border-radius:0.5rem; }
      .diagnostic-fact-label { margin:0; color:#315d77; font-size:0.82rem; font-weight:700; }
      .diagnostic-fact-value { margin:0.18rem 0 0; color:#173449; font-size:1.3rem; font-weight:700; font-variant-numeric:tabular-nums; }
      .diagnostic-fact-list p { margin:0.2rem 0 0.65rem; font-size:0.8rem; line-height:1.35; }
      .diagnostic-fact-list small { margin-top:auto; color:var(--muted); font-size:0.72rem; white-space:nowrap; }
      .diagnostic-credit-pair { display:grid; gap:0.4rem; margin:0.18rem 0 0.65rem; }
      .diagnostic-credit-pair > div { display:grid; grid-template-columns:minmax(0,1fr) max-content; align-items:baseline; gap:0.3rem; }
      .diagnostic-credit-pair dt { font-size:0.78rem; }
      .diagnostic-credit-pair dd { margin:0; }
      @media (max-width:1020px) { .diagnostic-fact-list { grid-template-columns:repeat(3,minmax(0,1fr)); } }
      @media (max-width:740px) { .diagnostic-fact-list { grid-template-columns:repeat(2,minmax(0,1fr)); } }
      @media (max-width:575px) { .diagnostic-fact-list { grid-template-columns:1fr; } }
      .diagnostic-grid { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:0.75rem; }
      .diagnostic-grid .diagnostic-signal { background:#f4f8fa; display:flex; flex-direction:column; }
      .diagnostic-signal h3 { margin:0; font-size:1.04rem; color:#173449; }
      .diagnostic-takeaway { margin:0.22rem 0 0.4rem; color:#315d77; font-size:0.88rem; font-weight:650; line-height:1.35; }
      .diagnostic-chart-footer { margin-top:0.65rem; }
      .diagnostic-emphasis { margin:0.45rem 0 0; font-size:clamp(1.35rem,2.4vw,1.92rem); line-height:1.2; font-weight:740; letter-spacing:-0.032em; color:#173449; }
      .diagnostic-emphasis span { font-size:0.64em; letter-spacing:0; }
      .diagnostic-earnings-table .risk { color:#95474b; }
      .diagnostic-caption { margin:0.3rem 0 0.45rem; color:var(--muted); font-size:0.75rem; }
      .diagnostic-signal a { font-size:0.79rem; font-weight:650; }
      .diagnostic-columns, .credit-columns { display:grid; grid-template-columns:repeat(var(--column-count,2),minmax(0,1fr)); gap:0.25rem; }
      .diagnostic-columns { margin:0.5rem 0 0.6rem; }
      .diagnostic-columns[role="radiogroup"] { position:relative; gap:0; margin-top:1.6rem; }
      .diagnostic-columns .diagnostic-column.shiller-slot { padding-inline:0; }
      .diagnostic-columns .shiller-readout { text-align:left; }
      .diagnostic-column.shiller-slot:hover .diagnostic-plot,
      .diagnostic-column.shiller-slot:has(input:focus-visible) .diagnostic-plot,
      .diagnostic-columns:not(:has(.shiller-slot:hover)) input:checked + .diagnostic-plot { background:#e2edf3; border-radius:2px; }
      .diagnostic-column.shiller-slot:has(input:focus-visible) .diagnostic-plot { outline:1px solid #55788f; outline-offset:-1px; }
      .diagnostic-column, .credit-bar-row { min-width:0; display:grid; align-content:start; text-align:center; color:var(--muted); font-size:0.7rem; }
      .diagnostic-column strong, .credit-bar-row strong { margin-top:0.25rem; color:#173449; font-size:0.83rem; font-variant-numeric:tabular-nums; }
      .diagnostic-plot { position:relative; height:4rem; }
      .diagnostic-plot::after { content:""; position:absolute; inset-inline:-0.25rem; top:var(--column-zero,100%); border-top:1px solid #aebfcb; }
      .diagnostic-column:first-child .diagnostic-plot::after, .credit-bar-row:first-child .diagnostic-plot::after { left:0; }
      .diagnostic-column:last-child .diagnostic-plot::after, .credit-bar-row:last-child .diagnostic-plot::after { right:0; }
      .diagnostic-plot i { position:absolute; inset-inline:0; margin-inline:auto; width:min(84%,2.6rem); border-radius:2px; background:#a6c1d2; }
      .diagnostic-column.emphasis i, .credit-bar-row[data-window="5"] i { background:#275776; }
      .diagnostic-earnings-table { width:100%; font-size:0.69rem; font-variant-numeric:tabular-nums; }
      .diagnostic-earnings-table td, .diagnostic-earnings-table th { padding:0.3rem 0.24rem; text-align:right; }
      .diagnostic-earnings-table th[scope="row"], .diagnostic-earnings-table th[rowspan] { text-align:left; }
      .diagnostic-earnings-table th[scope="colgroup"] { text-align:center; }
      .diagnostic-earnings-table td { white-space:nowrap; }
      .earnings-chart-dates { display:grid; grid-template-columns:repeat(var(--column-count),minmax(0,1fr)); gap:0.25rem; text-align:center; color:var(--muted); font-size:0.7rem; }
      .diagnostic-earnings-chart > .diagnostic-columns { margin-bottom:0.3rem; }
      .diagnostic-overview.earnings-overview { padding-top:0.45rem; }
      .earnings-detail-list { display:grid; gap:0.45rem; margin-top:0.75rem; }
      .earnings-detail-list .earnings-detail { border-top:0; margin:0; padding:0; }
      .earnings-detail > summary { border:1px solid #cadde8; border-radius:0.45rem; background:#e9f2f7; padding:0.3rem 0.5rem; }
      .earnings-detail[open] > summary { background:#dcebf4; }
      .earnings-detail > p { margin:0.5rem 0; }
      .credit-readings { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:0.45rem; margin-bottom:0.45rem; }
      .credit-reading { min-width:0; background:#fff; border:1px solid var(--line); border-radius:0.55rem; padding:0.5rem; font-variant-numeric:tabular-nums; }
      .credit-reading-title { display:grid; align-content:start; gap:0.1rem; margin-bottom:0.4rem; }
      .credit-reading-title a { color:#173449; }
      .credit-reading-title > span, .credit-reading time { font-size:0.69rem; color:var(--muted); }
      .credit-level { color:#173449; font-size:1.15rem; }
      .credit-reading time { display:block; margin-top:0.35rem; }
      .credit-bar-row[data-window="5"] .credit-wider { color:#95474b; }
      .credit-note { margin:0.4rem 0 0; color:var(--muted); font-size:0.69rem; }
      @media (max-width:900px) { .diagnostic-grid { grid-template-columns:repeat(2,minmax(0,1fr)); } .diagnostic-credit { grid-column:1 / -1; } }
      @media (max-width:680px) { .diagnostic-grid { grid-template-columns:1fr; } }
      @supports (grid-template-rows:subgrid) {
        @media (min-width:681px) {
          .diagnostic-grid { row-gap:0; }
          .diagnostic-grid .diagnostic-signal { display:grid; grid-row:span 4; grid-template-rows:subgrid; }
          .diagnostic-signal > header { grid-row:1; padding-bottom:0.45rem; }
          .diagnostic-overview { grid-row:2; padding-bottom:1.3rem; }
          .diagnostic-signal > .diagnostic-columns, .diagnostic-earnings-chart { grid-row:3; align-self:start; }
          .diagnostic-signal > .diagnostic-columns, .diagnostic-earnings-chart > .diagnostic-columns { margin-top:0; }
          .diagnostic-chart-footer { grid-row:4; align-self:start; }
          .diagnostic-chart-footer > :first-child { margin-top:0; }
          .credit-readings { grid-row:2 / 4; grid-template-rows:subgrid; row-gap:0; margin-bottom:0; }
          .credit-reading { display:grid; grid-row:span 2; grid-template-rows:subgrid; }
          .credit-reading-title { grid-row:1; }
          .credit-series-chart { grid-row:2; align-self:start; }
        }
      }
      .watch-grid, .liquidity-grid { display:grid; grid-template-columns:minmax(0,1fr); gap:0.85rem; }
      .watch-grid { margin-bottom:0.85rem; }
      .watch-grid > .card { margin-bottom:0; }
      .sector-reading { padding:clamp(0.75rem,2vw,1.15rem); background:#f2f7fa; border:1px solid var(--line); border-radius:0.65rem; }
      .sector-reading h3 { margin:0; font-size:clamp(1.05rem,2.4vw,1.35rem); color:var(--ink); }
      .sector-reading-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:0.55rem; margin-top:0.75rem; }
      .sector-reading-grid > div { padding:0.6rem 0.75rem; background:#fff; border:1px solid var(--line); border-radius:0.5rem; }
      .sector-reading-grid span, .sector-reading-note { color:var(--muted); font-size:0.79rem; }
      .sector-reading-grid strong { display:block; font-size:clamp(1.35rem,4vw,2rem); line-height:1.12; font-variant-numeric:tabular-nums; }
      .sector-reading-grid small { font-size:0.62em; color:var(--muted); }
      .sector-reading-note { margin:0.35rem 0 0; }
      @media (max-width:420px) { .sector-reading-grid { grid-template-columns:1fr; } }
      .sector-table.sector-movement-table { min-width:720px; }
      .sector-movement-table th:last-child { width:42%; min-width:17rem; }
      .sector-cascade-cell, .sector-cascade-scale { position:relative; }
      .sector-cascade-plot, .sector-cascade-axis { position:absolute; inset:0 6.05rem 0 0.85rem; pointer-events:none; }
      .sector-cascade-plot { background:var(--cascade-guides); }
      .sector-cascade-axis i { position:absolute; top:50%; transform:translate(-50%,-50%); color:#466279; font-size:0.73rem; font-style:normal; font-weight:650; }
      .sector-cascade-plot::before { content:""; position:absolute; left:var(--cascade-zero); inset-block:0; border-left:1px solid #90a9bb; }
      .sector-cascade-plot::after { content:""; position:absolute; inset:0; opacity:0.65; background:
        repeating-linear-gradient(#8ba5b7 0 3px,transparent 3px 6px) var(--step-start) top / 1px 50% no-repeat,
        repeating-linear-gradient(#8ba5b7 0 3px,transparent 3px 6px) var(--step-end) bottom / 1px 50% no-repeat; }
      .sector-movement-table tbody tr:first-child + tr .sector-cascade-plot::after {
        background:repeating-linear-gradient(#8ba5b7 0 3px,transparent 3px 6px) var(--step-end) bottom / 1px 50% no-repeat;
      }
      .sector-movement-table tbody tr:last-child .sector-cascade-plot::after {
        background:repeating-linear-gradient(#8ba5b7 0 3px,transparent 3px 6px) var(--step-start) top / 1px 50% no-repeat;
      }
      .sector-cascade-bar, .sector-cascade-end { position:absolute; z-index:1; top:50%; }
      .sector-cascade-bar { transform:translateY(-50%); height:0.75rem; border-radius:0.2rem; }
      .sector-cascade-end { left:var(--step-end); transform:translate(-50%,-50%); width:0.47rem; height:0.47rem; border-radius:50%; border:1px solid #fff; box-shadow:0 0 0 1px currentColor; }
      .sector-cascade-plot .loss { background:#bc625c; color:#a34640; }
      .sector-cascade-plot .gain { background:#388970; color:#2a755e; }
      .sector-cascade-plot .flat { background:#8096a6; color:#637e91; }
      .sector-cascade-bar.total { height:0.92rem; background:#245d80; }
      .sector-cascade-end.total { background:#245d80; color:#1e4d6c; }
      .sector-cascade-value { font-weight:740; }
      .sector-table .sector-cascade-running { font-size:0.68rem; font-weight:500; margin-top:0.04rem; }
      .sector-total-row { background:#e9f2f7; border-top:1px solid #cbdde8; font-weight:700; }
      .sector-total-row .sector-cascade-plot::after { content:none; }
      @media (max-width:760px) {
        .sector-table.sector-movement-table { table-layout:fixed; }
        .sector-movement-table th:last-child { width:14rem; min-width:14rem; }
        .sector-movement-table thead th:first-child, .sector-movement-table tbody th:first-child { position:sticky; left:0; width:7rem; white-space:normal; z-index:2; background:#fff; }
        .sector-movement-table thead th:first-child, .sector-movement-table .sector-index-row th:first-child { background:#e9f2f7; }
      }
      @media (max-width:360px) {
        .sector-movement-table th:last-child { width:11rem; min-width:11rem; }
        .sector-movement-table thead th:first-child, .sector-movement-table tbody th:first-child { width:5.5rem; overflow-wrap:anywhere; }
      }
      .sector-view > summary { cursor:pointer; padding:0.62rem 0.75rem; border-radius:0.38rem; background:#edf4f8; color:#274a61; font-weight:700; margin-bottom:0.7rem; }
      .sector-view + .sector-view { margin-top:1rem; }
      .sector-view:not([open]) > summary { margin-bottom:0; }
      .sector-table-wrap { overflow-x:auto; margin-top:0.75rem; }
      .sector-table-wrap:focus-visible { outline:2px solid #347ba5; outline-offset:3px; }
      .sector-table { min-width:630px; font-variant-numeric:tabular-nums; }
      .sector-table th, .sector-table td { vertical-align:middle; white-space:nowrap; }
      .sector-order-controls { border:0; padding:0; margin:0.6rem 0 0; display:flex; flex-wrap:wrap; gap:0.3rem; }
      .sector-period-heading { display:flex; align-items:center; justify-content:flex-end; gap:0.35rem 0.6rem; }
      .sector-period-select { min-height:1.75rem; padding:0.15rem 0.32rem; color:var(--ink); background:#fff; border:1px solid #cbdde8; border-radius:0.38rem; font:inherit; font-weight:650; }
      .sector-period-select:focus-visible { outline:2px solid #347ba5; outline-offset:2px; }
      .sector-order-controls legend { color:var(--muted); font-size:0.73rem; padding:0 0 0.3rem; }
      .sector-order-controls label { position:relative; cursor:pointer; }
      .sector-order-controls input { position:absolute; width:1px; height:1px; opacity:0; }
      .sector-order-controls span { display:block; padding:0.24rem 0.45rem; border-radius:0.32rem; background:#f3f7fa; color:#38576d; font-size:0.73rem; }
      .sector-order-controls input:checked + span { background:#dcebf4; font-weight:700; color:#173449; }
      .sector-order-controls input:focus-visible + span { outline:2px solid #347ba5; outline-offset:2px; }
      .sector-sorted thead label { cursor:pointer; }
      .sector-sorted thead label:hover { text-decoration:underline; }
      .sector-period, .sector-sorted:not([data-sort="weight"]) { display:none; }
      .sector-order[data-selected-period="move_5"] [data-period="move_5"],
      .sector-order[data-selected-period="move_20"] [data-period="move_20"],
      .sector-order[data-selected-period="ytd"] [data-period="ytd"] { display:block; }
      .sector-order:has(input[name="sector-order"]:checked) .sector-sorted { display:none; }
      .sector-order:has(#sector-order-weight:checked) [data-sort="weight"],
      .sector-order:has(#sector-order-move_5:checked) [data-sort="move_5"],
      .sector-order:has(#sector-order-move_20:checked) [data-sort="move_20"],
      .sector-order:has(#sector-order-ytd:checked) [data-sort="ytd"],
      .sector-order:has(#sector-order-contribution:checked) [data-sort="contribution"] { display:table; }
      .sector-table tbody th { background:transparent; color:var(--ink); font-size:0.84rem; }
      .sector-table small { display:block; font-size:0.69rem; color:var(--muted); font-weight:500; }
      .sector-table th:not(:first-child), .sector-table td { text-align:right; }
      .sector-table tbody tr:nth-child(even) { background:#f7fafc; }
      .sector-table tbody .sector-index-row { background:#e9f2f7; font-weight:720; }
      .sector-table .sector-index-row th { color:#214b64; }
      .sector-valuation-table { min-width:475px; }
      .sector-loss { color:#922e2a; }
      .sector-gain { color:#246047; }
      .sector-contribution { display:grid; grid-template-columns:minmax(58px,1fr) 5.2rem; align-items:center; gap:0.45rem; }
      .sector-track { position:relative; height:0.48rem; background:linear-gradient(90deg, #edf2f6 49.5%, #8094a4 49.5% 50.5%, #edf2f6 50.5%); }
      .sector-track i { position:absolute; height:100%; border-radius:2px; }
      .sector-track .down { right:50%; background:#bc625c; }
      .sector-track .up { left:50%; background:#539273; }
      .valuation-track .down { background:#6793ab; }
      .valuation-track .up { background:#6b708f; }
      .subhead { font-weight:700; font-size:0.87rem; margin:1rem 0 0.5rem; color:var(--ink); }
      .subhead:first-child { margin-top:0; }

      /* Cards: sharp corners and a thin rule, not a rounded UI panel --
         the printed-report register this whole redesign aims for. */
      .card { min-width:0; background:var(--panel); border:1px solid var(--line); border-radius:0.85rem; padding:clamp(0.75rem,2vw,1.25rem); margin-bottom:0.85rem; box-shadow:0 2px 6px #16354a0a; }
      .card h2 { margin:0 0 0.85rem; color:var(--ink); font-size:clamp(1.05rem,2vw,1.35rem); font-weight:720; letter-spacing:-0.025em; }
      details.card summary, .section-details summary { cursor:pointer; font-weight:650; color:#38576d; }
      .section-details { border-top:1px solid var(--line); padding-top:0.66rem; margin-top:0.7rem; font-size:0.79rem; }
      .section-details:not([open]) summary:hover { color:var(--brand); }
      .diagnostic-detail { margin:0 0 0.65rem; background:var(--panel); border:1px solid var(--line); border-radius:0.6rem; }
      .diagnostic-detail > summary { cursor:pointer; padding:0.7rem 0.9rem; color:#274a61; font-weight:700; }
      .diagnostic-detail > summary:hover { background:#f4f8fa; border-radius:inherit; }
      .diagnostic-detail > summary span { display:inline-block; margin-left:0.5em; color:var(--muted); font-size:0.8rem; font-weight:500; }
      .diagnostic-detail-body { padding:0.25rem clamp(0.45rem,1.6vw,0.85rem) 0; }
      .panel-caption { margin:0.6rem 0 0; font-size:0.73rem; color:var(--muted); }

      /* Accent: the card's left rule picks up the same ok/warn/bad/
         neutral color already used for dots and pills -- one status
         language throughout, not a second one. Used on "Estado hoy"
         so the single dominant message is visible before reading a
         word of text. */
      .card.accent-ok { border-top:3px solid #2f8f4e; }
      .card.accent-warn { border-top:3px solid #a76b16; }
      .card.accent-bad { border-top:3px solid #bc4541; }
      .card.accent-neutral { border-top:3px solid #84949e; }

      .market-snapshot { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:0.5rem 0.8rem; margin-bottom:0.7rem; }
      .market-close { min-width:0; }
      .market-close p { margin:0; color:var(--muted); font-size:0.76rem; font-variant-numeric:tabular-nums; }
      .market-close strong { display:block; font-size:clamp(1.65rem,3vw,2.34rem); line-height:1.1; color:#173449; font-weight:740; letter-spacing:-0.045em; margin:0.2rem 0; }
      .headline-action { display:inline-flex; align-items:center; gap:0.4rem; padding:0.35rem 0.62rem; border-radius:2rem; color:#435361; background:#ecf0f3; font-size:0.8rem; font-weight:700; }
      .headline-action.warn { color:#714908; background:#fff1d9; }
      .headline-action.bad { color:#8b2f2c; background:#ffedeb; }
      .headline-action.ok { color:#235944; background:#e9f4ed; }
      .dot { display:inline-block; width:8px; height:8px; border-radius:50%; flex-shrink:0; }
      .dot.ok { background:#2f8f4e; }
      /* Deliberately a duller ochre, not a bright gold -- Armando's
         point: "Conservar" must not read as "casi verde / atención,
         oportunidad" the way a shinier amber can. Dulled toward brown
         so it reads as cautious/limited, not as a near-green invite. */
      .dot.warn { background:#96650f; }
      .dot.bad { background:#c23b3b; }
      .dot.neutral { background:#999; }

      /* Tables: horizontal rules only (already right), muted small-caps
         column headers, numbers right-aligned and tabular for
         scanability -- the three habits that read as "financial
         report" rather than "app table". */
      table { border-collapse:collapse; width:100%; font-size:0.83rem; margin-bottom:0.5rem; table-layout:auto; }
      td, th { text-align:left; padding:0.48rem clamp(0.2rem,1vw,0.65rem); border-bottom:1px solid #e8eef3; vertical-align:top; overflow-wrap:anywhere; }
      /* Headers are always short single-line labels by design -- force
         it, don't hope for it: Armando's real screenshot showed
         "Serie completa (1871-2026)" wrapping to two lines once
         uppercase+letter-spacing widened it past its column. nowrap
         makes the table claim the width it needs instead of folding
         the label. */
      th { color:#495f72; background:#f3f7fa; font-weight:700; font-size:0.73rem; }
      td.num, th.num { text-align:right; font-variant-numeric:tabular-nums; }
      .kv { max-width:640px; }
      .kv td:first-child { width:55%; }

      .daily-kpi-grid.risk-grid { grid-template-columns:repeat(3,minmax(0,1fr)); }
      .risk-tile { min-width:0; display:grid; }
      .patrimonio-panel { --profile:#214f70; border:1px solid var(--line); border-radius:0.85rem; overflow:hidden; background:#fff; }
      .patrimonio-panel.patrimonio-aml { --profile:#155e56; }
      .patrimonio-header { background:var(--profile); color:#fff; padding:1rem clamp(0.9rem,3vw,1.6rem); display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:0.5rem 1.6rem; }
      .patrimonio-header h3 { margin:0; color:inherit; font-size:clamp(1.5rem,4vw,2.1rem); line-height:1.04; letter-spacing:-0.03em; }
      .patrimonio-header p, .patrimonio-total span { color:#e4f0f7; margin:0.18rem 0 0; font-size:0.83rem; }
      .patrimonio-total { text-align:right; }
      .patrimonio-total strong { display:block; font-size:clamp(1.55rem,4vw,2.2rem); line-height:1.12; font-variant-numeric:tabular-nums; letter-spacing:-0.025em; }
      .patrimonio-body { padding:clamp(0.8rem,2.5vw,1.45rem); }
      .patrimonio-action { display:flex; flex-wrap:wrap; align-items:baseline; gap:0.2rem 0.75rem; margin:0 0 0.85rem; padding:0.65rem 0.85rem; background:#edf4f8; border-left:3px solid var(--profile); border-radius:0.4rem; }
      .patrimonio-action.ready { background:#e9f6f0; border-color:#398269; }
      .patrimonio-action strong { font-size:1.04rem; }
      .patrimonio-action span { color:var(--muted); font-size:0.8rem; }
      .patrimonio-main { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,0.9fr); gap:0.9rem; }
      .patrimonio-main section { border:1px solid var(--line); border-radius:0.65rem; padding:0.85rem 0.95rem; min-width:0; }
      .patrimonio-main h4 { font-size:1rem; margin:0 0 0.65rem; }
      .patrimonio-composition { --safety:#327ea1; --engine:#266e60; --income:#a96b2c; display:flex; flex-wrap:wrap; align-items:center; justify-content:center; gap:0.75rem 1rem; }
      .patrimonio-ring { flex:0 0 auto; width:clamp(7.5rem,11vw,9rem); aspect-ratio:1; display:grid; place-items:center; border-radius:50%; background:conic-gradient(var(--safety) 0 var(--safety-end),var(--engine) var(--safety-end) var(--engine-end),var(--income) var(--engine-end) 100%); }
      .patrimonio-ring-center { width:73%; aspect-ratio:1; display:grid; place-content:center; padding:0.25rem; border-radius:50%; background:var(--panel); text-align:center; }
      .patrimonio-ring-center strong { color:#173449; font-size:clamp(1.15rem,1.8vw,1.45rem); line-height:1.15; font-variant-numeric:tabular-nums; }
      .patrimonio-ring-center span { color:var(--muted); font-size:0.69rem; }
      .patrimonio-legend .safety { background:var(--safety); }
      .patrimonio-legend .engine { background:var(--engine); }
      .patrimonio-legend .income { background:var(--income); }
      .patrimonio-legend { flex:1 1 13rem; min-width:0; margin:0; }
      .patrimonio-legend > div { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:0.2rem 0.6rem; padding:0.3rem 0; }
      .patrimonio-legend > div + div { border-top:1px solid var(--line); }
      .patrimonio-legend i { display:inline-block; width:0.6rem; height:0.6rem; border-radius:50%; margin-right:0.42rem; }
      .patrimonio-legend dd { margin:0; font-weight:700; font-variant-numeric:tabular-nums; }
      .patrimonio-legend dd span { display:inline-block; min-width:3.1rem; color:var(--muted); text-align:right; margin-left:0.35rem; font-size:0.82rem; }
      .patrimonio-liquid-head { display:flex; flex-wrap:wrap; align-items:baseline; gap:0.4rem 0.65rem; }
      .patrimonio-liquid { font-size:clamp(1.35rem,3vw,1.8rem); line-height:1.1; letter-spacing:-0.025em; font-variant-numeric:tabular-nums; }
      .patrimonio-range { height:0.58rem; background:#e6edf2; border-radius:1rem; position:relative; margin:0.85rem 0.45rem 0.5rem; }
      .patrimonio-target { position:absolute; inset-block:0; background:#9bc6af; border-inline:1px solid #557f69; }
      .patrimonio-marker { position:absolute; top:50%; width:0.85rem; height:0.85rem; border:2px solid #fff; outline:1px solid currentColor; border-radius:50%; background:currentColor; color:#34566c; transform:translate(-50%,-50%); }
      .patrimonio-marker.bad, .patrimonio-cash .bad { color:#a83235; }
      .patrimonio-marker.warn { color:#84580c; }
      .patrimonio-marker.ok, .patrimonio-cash .ok { color:#236a51; }
      .patrimonio-bounds { display:flex; justify-content:space-between; flex-wrap:wrap; gap:0.3rem 0.6rem; font-size:0.77rem; color:var(--muted); }
      .patrimonio-bounds strong { color:var(--ink); margin-left:0.15rem; }
      .patrimonio-note { margin:0.6rem 0 0; color:var(--muted); font-size:0.82rem; }
      .patrimonio-cash, .patrimonio-permissions { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:0.5rem 0.8rem; margin:0.85rem 0 0; padding:0.65rem 0.85rem; background:#f1f6fa; border-radius:0.55rem; }
      .patrimonio-permissions { background:#fff; border:1px solid var(--line); }
      .patrimonio-cash dt, .patrimonio-permissions dt { color:var(--muted); font-size:0.77rem; }
      .patrimonio-cash dd, .patrimonio-permissions dd { margin:0.15rem 0 0; font-weight:700; font-variant-numeric:tabular-nums; overflow-wrap:anywhere; }
      .patrimonio-status { margin:0.5rem 0 0; }
      .patrimonio-status > div { display:flex; flex-wrap:wrap; justify-content:space-between; gap:0.25rem 0.6rem; padding:0.4rem 0; border-top:1px solid var(--line); }
      .patrimonio-status dd { margin:0; font-weight:650; }
      .thesis-grid { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1.35fr) minmax(0,1fr); background:var(--panel); border-block:1px solid var(--line); }
      .thesis-panel { min-width:0; padding:0.85rem 1rem; }
      .thesis-panel + .thesis-panel { border-inline-start:1px solid var(--line); }
      .thesis-panel h3 { margin:0 0 0.65rem; font-size:1.04rem; letter-spacing:0; }
      .thesis-label { margin:0 0 0.2rem; color:var(--muted); font-size:0.78rem; }
      .thesis-value { margin:0 0 0.35rem; font-size:1.7rem; font-weight:710; line-height:1.16; letter-spacing:0; font-variant-numeric:tabular-nums; }
      .thesis-meta, .thesis-link, .thesis-fallback { margin:0.25rem 0 0; font-size:0.77rem; line-height:1.35; }
      .thesis-meta, .thesis-fallback { color:var(--muted); }
      .thesis-link, .thesis-fallback { display:inline-block; }
      .thesis-indicator { border-top:1px solid var(--line); margin-top:0.55rem; padding-top:0.5rem; }
      .thesis-indicator-line { display:flex; flex-wrap:wrap; align-items:baseline; justify-content:space-between; gap:0.15rem 0.65rem; }
      .thesis-indicator-line h4 { margin:0; font-size:0.83rem; }
      .thesis-indicator-line .shiller-value { margin:0; font-size:1.12rem; white-space:nowrap; letter-spacing:0; }
      .thesis-indicator-line a, .thesis-rules { font-size:0.74rem; }
      .thesis-rules p { margin:0.3rem 0 0; }
      .msci-reading { display:grid; grid-template-columns:minmax(0,1fr) auto; }
      .msci-gauge { margin:0.65rem 0 0.4rem; }
      .msci-track { display:flex; position:relative; height:0.56rem; background:var(--line); }
      .msci-band { display:block; height:100%; }
      .msci-band.normal { background:#bad8c2; }
      .msci-band.amber { background:#efd49c; }
      .msci-band.red { background:#ecc0be; }
      .msci-band + .msci-band { border-inline-start:1px solid var(--panel); }
      .msci-tick, .msci-marker, .msci-cut { position:absolute; left:var(--at); transform:translateX(-50%); }
      .msci-tick { top:0; height:calc(100% + 0.24rem); border-inline-start:1px solid var(--ink); }
      .msci-marker { inset-block:-0.22rem; width:0.23rem; background:var(--ink); outline:1px solid var(--panel); z-index:1; }
      .msci-axis { position:relative; display:flex; justify-content:space-between; margin-top:0.26rem; font-size:0.7rem; color:var(--muted); line-height:1.2; font-variant-numeric:tabular-nums; }
      .msci-cut { font-weight:650; }
      .thesis-valuation { margin-top:0.65rem; }
      @media (max-width:760px) {
        .thesis-grid { grid-template-columns:1fr; }
        .thesis-panel + .thesis-panel { border-inline-start:0; border-top:1px solid var(--line); }
      }
      @media (max-width:760px) {
        .daily-kpi-grid.risk-grid, .patrimonio-main { grid-template-columns:1fr; }
        .patrimonio-total { text-align:left; }
      }
      @media (max-width:480px) {
        .patrimonio-header { flex-direction:column; align-items:flex-start; }
        .patrimonio-permissions { grid-template-columns:1fr; }
      }

      .shiller-toolbar { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:0.65rem; margin:0.9rem 0 1rem; }
      .shiller-toolbar p { margin:0; color:#46535f; }
      .shiller-toolbar strong { color:#182b3a; margin-left:0.3rem; font-variant-numeric:tabular-nums; }
      .shiller-toolbar a { color:#245777; background:#edf4f8; padding:0.42rem 0.7rem; border-radius:0.4rem; text-decoration:none; font-weight:650; }
      .shiller-toolbar a:hover, .shiller-toolbar a:focus-visible { text-decoration:underline; }
      .shiller-grid, .daily-kpi-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:0.85rem; }
      .shiller-kpi { min-width:0; border:1px solid #dfe8ee; border-radius:0.67rem; background:#f6fafc; padding:clamp(0.64rem,1.6vw,1rem); }
      .watch-grid .watch-quote { border:0; background:none; padding:0; }
      .watch-grid > .card:not([class*="accent-"]) { border-top:3px solid #aebfcb; }
      .watch-quote-overview { margin-bottom:0.7rem; }
      .watch-grid .watch-quote-overview h3 { font-size:0.76rem; font-weight:400; color:var(--muted); }
      .watch-grid .watch-quote-overview .shiller-value { font-size:clamp(1.65rem,3vw,2.34rem); line-height:1.1; font-weight:740; letter-spacing:-0.045em; margin:0.2rem 0; }
      .watch-grid .watch-quote-overview .kpi-subtitle { margin:0; font-size:0.76rem; }
      .watch-quote-chart { display:flex; flex-direction:column; padding:clamp(0.64rem,1.6vw,1rem); border:1px solid #dfe8ee; border-radius:0.67rem; background:#f6fafc; }
      .watch-quote-chart h4 { margin:0; color:#465b6b; font-size:0.86rem; font-weight:650; }
      .watch-quote-chart .shiller-chart { height:auto; flex:1 0 4.7rem; border-bottom:1px solid var(--line); }
      .watch-card-footer { margin-top:0.65rem; }
      .watch-card-footer > .panel-caption:first-child { margin-top:0; }
      .kpi-value-row { display:flex; flex-wrap:wrap; align-items:baseline; gap:0 0.6rem; }
      .exchange-change { color:var(--muted); font-size:0.84rem; font-weight:700; font-variant-numeric:tabular-nums; white-space:nowrap; }
      .exchange-change.positive { color:#235944; }
      .exchange-change.negative { color:#862d2a; }
      .shiller-kpi h3 { margin:0; color:#465b6b; font-size:0.86rem; font-weight:650; }
      .shiller-value { color:#173449; font-size:clamp(1.7rem, 3vw, 2.45rem); font-weight:750; font-variant-numeric:tabular-nums; letter-spacing:-0.035em; line-height:1.15; margin:0.3rem 0 0.75rem; }
      .kpi-negative { background:#fff1f0; border-color:#ebc0bd; }
      .kpi-negative .shiller-value { color:#862d2a; }
      .kpi-positive { background:#edf8f0; border-color:#bedcca; }
      .kpi-positive .shiller-value { color:#235944; }
      .shiller-chart { position:relative; height:3.3rem; display:grid; grid-auto-flow:column; grid-auto-columns:minmax(0,1fr); margin-top:1.75rem; }
      .shiller-baseline { position:absolute; inset-inline:0; border-top:1px solid #aebeca; }
      .shiller-slot { cursor:pointer; padding-inline:clamp(1px,0.3vw,3px); }
      .shiller-slot input { position:absolute; width:1px; height:1px; opacity:0; }
      .shiller-plot { display:block; position:relative; height:100%; border-radius:2px; }
      .shiller-bar { position:absolute; inset-inline:0; background:#a6c1d2; border-radius:2px; }
      .shiller-current { background:#295c7c; }
      .kpi-point { position:absolute; left:50%; width:7px; height:7px; border-radius:50%; background:#789eb5; transform:translate(-50%,-50%); }
      .kpi-point.shiller-current { width:9px; height:9px; background:#295c7c; }
      .shiller-zero { min-height:2px; transform:translateY(-1px); }
      .shiller-slot:hover .shiller-plot, .shiller-slot:has(input:focus-visible) .shiller-plot { background:#dfeaf1; outline:1px solid #55788f; }
      .shiller-readout { display:none; position:absolute; inset-inline:0; bottom:calc(100% + 0.3rem); color:#38536a; font-size:0.76rem; font-variant-numeric:tabular-nums; pointer-events:none; }
      .shiller-readout strong { margin-left:0.3em; color:#173449; }
      .shiller-slot:hover .shiller-readout,
      :is(.shiller-chart, .diagnostic-columns):not(:has(.shiller-slot:hover)) input:checked ~ .shiller-readout,
      :is(.shiller-chart, .diagnostic-columns):not(:has(.shiller-slot:hover, input:checked)) input:focus-visible ~ .shiller-readout { display:block; }
      .shiller-dates { display:flex; justify-content:space-between; margin-top:0.28rem; font-variant-numeric:tabular-nums; }
      .shiller-dates, .shiller-caption { color:#526675; font-size:0.72rem; }
      .shiller-references { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:0.45rem; margin:0.65rem 0 0; padding-top:0.55rem; border-top:1px solid #dfe8ee; }
      .shiller-references dt { color:#526675; font-size:0.72rem; }
      .shiller-references dd { margin:0.1rem 0 0; color:#23465e; font-weight:700; font-variant-numeric:tabular-nums; }
      .kpi-subtitle { margin:0.15rem 0 0; }
      .kpi-benchmark { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); margin:0.6rem 0 0.85rem; border:1px solid #dfeaf1; border-radius:0.55rem; background:#fff; overflow:hidden; }
      .kpi-benchmark > div { display:grid; grid-template-rows:1fr auto; min-width:0; padding:0.65rem clamp(0.35rem,2vw,0.8rem); }
      .kpi-benchmark-latest { background:#e9f2f7; border-inline-end:1px solid #dfeaf1; }
      .kpi-benchmark dt { color:#465b6b; font-size:0.76rem; font-weight:650; }
      .kpi-benchmark .shiller-value { margin:0.22rem 0 0; font-size:clamp(1.35rem,3vw,2.1rem); }
      .kpi-benchmark-reference .shiller-value { color:#3e5261; }
      .kpi-timeline-label { margin:0; color:#465b6b; font-size:0.74rem; font-weight:650; }
      @media (min-width:900px) { .shiller-grid { grid-template-columns:repeat(3,minmax(0,1fr)); } }
      @media (min-width:820px) { .watch-grid { grid-template-columns:minmax(0,1.65fr) minmax(0,1fr); }  }
      @supports (grid-template-rows:subgrid) {
        @media (min-width:820px) {
          .watch-grid { row-gap:0; }
          .watch-grid > .card { display:grid; grid-row:span 4; grid-template-rows:subgrid; }
          .watch-grid > .card > h2 { grid-row:1; }
          .watch-grid > .card > .market-overview { grid-row:2; }
          .watch-grid .sp500-series { grid-row:3; }
          .watch-grid > .card > .watch-card-footer { grid-row:4; }
          .watch-quote { display:grid; grid-row:2 / 5; grid-template-rows:subgrid; }
        }
      }
      @media (max-width:480px) { .shiller-grid, .daily-kpi-grid { grid-template-columns:1fr; } }

      /* Stat strip: a small set of headline numbers reads as tiles,
         not as a cramped two-column list -- the same "one number, one
         label, side by side" pattern a diagnostic deck uses for
         top-line metrics. */
      .stat-strip { display:flex; flex-wrap:wrap; gap:2rem; margin:0.5rem 0 1rem; }
      .stat-value { font-size:1.5rem; font-weight:700; letter-spacing:-0.01em; }
      .stat-label { font-size:0.76rem; color:#666; margin-top:0.15rem; max-width:11rem; }
      .patrimonio-block { border-left:3px solid #ccc; padding-left:1rem; margin-bottom:1rem; }

      /* Pills: a status chip, not a rounded UI badge -- radius tight
         enough to read as a printed tag. Not uppercased: several pill
         values here are full sentences ("Muy alto frente al histórico
         comparable"), not short codes, and uppercase hurts readability
         at that length -- unlike table headers, which are always
         short single words. */
      .pill { display:inline-block; padding:0.12rem 0.55rem; border-radius:3px; font-size:0.8rem; font-weight:700; }
      .pill.ok { background:#dcefdc; color:#2f6b2f; }
      .pill.warn { background:#f0e6d3; color:#6b4a12; }
      .pill.bad { background:#f6d9d9; color:#a12b2b; }
      .pill.neutral { background:#e6e6e6; color:#555; }
      .note { font-size:0.82rem; color:#666; margin-top:0.3rem; }

      /* Caveat: a guardrail sentence, not a footnote -- distinct from
         .note so it holds its own next to a stat-strip's large
         numbers. Armando's point: a big "10,2%" must not read as a
         recommendation; the sentence that says it isn't one needs
         real visual weight, not gray caption text easy to skip. Left
         rule uses the same warn ochre as the status language --
         a caution, not a decorative box. */
      .caveat { font-size:0.8rem; color:#60430d; background:#fff6e5; border-left:2px solid #a76b16; border-radius:0.3rem; padding:0.48rem 0.62rem; margin:0.55rem 0 0.75rem; }

    </style>
    """

    return f"""<!DOCTYPE html>
<html lang="es">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>SOP · Panel operativo</title>{style}</head>
<body>
<header class="dashboard-header">
  <div class="dashboard-shell">
    <div class="dashboard-heading">
      <h1>Panel operativo <span>SOP</span></h1>
      <p>Panel generado <time datetime="{generated_at.isoformat(timespec='minutes')}">{generated_at:%d/%m/%Y · %H:%M}</time> · Madrid</p>
    </div>
    {source_dates}
  </div>
</header>
<nav class="dashboard-nav" aria-label="Secciones del panel">
  <div class="dashboard-shell">
    <a href="#auditoria" aria-current="location">Auditoría diaria</a>
    <a href="#diagnostico">Diagnóstico y evidencia</a>
    <a href="#tesis">Tesis S&amp;P 500</a>
    <a href="#patrimonio">Decisión patrimonial</a>
  </div>
</nav>
<main class="dashboard-shell">
  <section id="auditoria" class="sop-level" aria-labelledby="audit-heading">
    <div class="level-heading"><span aria-hidden="true">01</span><h2 id="audit-heading">Auditoría diaria</h2></div>
    <div id="vigilancia" class="watch-grid">{daily_card}{exchange_card}</div>
    {risk_card}
  </section>
  <section id="diagnostico" class="sop-level" aria-labelledby="diagnosis-heading">
    <div class="level-heading"><span aria-hidden="true">02</span><h2 id="diagnosis-heading">Diagnóstico y evidencia</h2></div>
    {diagnostic}
    <details class="diagnostic-detail">
      <summary>Detalle sectorial <span>Tabla, cascada y PER por sector</span></summary>
      <div id="sectores" class="diagnostic-detail-body">{sector_card}</div>
    </details>
    <details id="historico" class="diagnostic-detail">
      <summary>Histórico mensual y precedentes · Shiller</summary>
      <div class="diagnostic-detail-body">{market_card}</div>
    </details>
  </section>
  {thesis}
  <section id="patrimonio" class="sop-level" aria-labelledby="decision-heading">
    <div class="level-heading"><span aria-hidden="true">04</span><h2 id="decision-heading">Decisión patrimonial</h2></div>
    {patrimonio_card}
  </section>
  {technical_card}
</main>
<script>
  (() => {{
    const nav = document.querySelector(".dashboard-nav");
    const links = [...nav.querySelectorAll("a")];
    const sections = links.map(link => document.getElementById(link.hash.slice(1)));
    let active = 0;
    function updateSection() {{
      const cutoff = nav.getBoundingClientRect().bottom + 28;
      let next = 0;
      sections.forEach((section, index) => {{
        if (section.getBoundingClientRect().top <= cutoff) next = index;
      }});
      if (next === active) return;
      links[active].removeAttribute("aria-current");
      links[next].setAttribute("aria-current", "location");
      active = next;
    }}
    window.addEventListener("scroll", updateSection, {{passive:true}});
    window.addEventListener("resize", updateSection);
    window.addEventListener("pageshow", updateSection);
    updateSection();
  }})();
</script>
</body>
</html>
"""


def load_sp500_watch_data() -> dict:
    today = datetime.now(ZoneInfo("America/New_York")).date()
    with ThreadPoolExecutor(max_workers=2) as pool:
        fred = pool.submit(load_dashboard_sp500, today)
        cboe = pool.submit(load_indicator_series, CBOE_SP500_CSV, "DATE", "SPX",
                           date_format="%m/%d/%Y", today=today, limit=21)
        return {"daily_sp500": fred.result(), "cboe_sp500": cboe.result()}


def load_dashboard_market_data() -> dict:
    today = datetime.now(ZoneInfo("America/New_York")).date()
    data = {}
    data["daily_sp500"] = load_dashboard_sp500(today)
    data["eur_usd"] = load_ecb_exchange_rates()
    data["factset_outlook"] = {}
    context, earnings, using_archive = load_factset_reports(today, data["factset_outlook"])
    data.update(factset_context=context, factset_earnings=earnings, factset_earnings_using_archive=using_archive,
                forward_valuation=context.valuation if context else None)
    data["sectors"] = load_sector_snapshot(today)
    gold_start = today - timedelta(days=40)
    gold_url = f"https://pmm.umicore.com/api/chart/export/csv/AU/{gold_start}/{today}/AMAK/"
    with ThreadPoolExecutor(max_workers=8) as pool:
        credit = {series_id: pool.submit(load_credit_spreads, series_id, today) for series_id in FRED_CREDIT_SERIES}
        cboe_sp500 = pool.submit(load_indicator_series, CBOE_SP500_CSV, "DATE", "SPX",
                               date_format="%m/%d/%Y", today=today, limit=21)
        bitcoin = pool.submit(load_dashboard_bitcoin, today)
        vix = pool.submit(load_indicator_series, VIX_CSV, "DATE", "CLOSE", date_format="%m/%d/%Y", today=today)
        gold = pool.submit(load_indicator_series, gold_url, "Date", "€ / kg", separator=";", today=today)
        acwi = pool.submit(load_msci_weight, MSCI_ACWI_PDF, "ACWI", today)
        usa = pool.submit(load_msci_weight, MSCI_USA_PDF, "USA", today)
        readings, fallback = resolve_msci_readings({"ACWI": acwi.result(), "USA": usa.result()}, today)
        data.update(cboe_sp500=cboe_sp500.result(), bitcoin=bitcoin.result(), vix=vix.result(), gold=[(day, price * 0.0311034768) for day, price in gold.result()],
                    msci_acwi=readings.get("ACWI"), msci_usa=readings.get("USA"),
                    msci_fallback=fallback, msci_checked_at=datetime.now(ZoneInfo("Europe/Madrid")),
                    credit_spreads={key: future.result() for key, future in credit.items()})
    data["valuation_months"] = pe_month_window(today)
    data["forward_history"] = load_factset_monthly_pe(data["valuation_months"], data["forward_valuation"], today)
    return data


def main() -> None:
    market = load_dashboard_market_data()
    data = build_dashboard_data(confirmed_daily_drawdown=confirmed_sp500_drawdown(market["daily_sp500"]))
    if data.get("personal_capacity_available"):
        data["capacity_source_dates"] = capacity_source_dates(datetime.now(ZoneInfo("Europe/Madrid")).date())
    data.update(market)
    output = render_html(data)

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(output, encoding="utf-8")

    print(f"Dashboard generado: {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
