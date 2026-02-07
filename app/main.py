from __future__ import annotations

import csv
import difflib
import io
import os
import statistics
import subprocess
from calendar import monthrange
from datetime import datetime
from pathlib import Path
from typing import Optional

from dateutil import parser
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.data.incentives import BENEFITS, PROGRAMS, STATE_NAME_BY_CODE, UTILITY_INDEX, UTILITY_NAMES
from app.services.incentives import get_programs

APP_ROOT = Path(__file__).resolve().parent
UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", "/tmp/energy_storage_uploads"))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
GENERATED_DIR = UPLOAD_DIR / "generated_models"
GENERATED_DIR.mkdir(parents=True, exist_ok=True)
MODEL_TEMPLATE_XLSX = Path(
    os.getenv(
        "MODEL_TEMPLATE_XLSX",
        "/Users/zhengjieyang/Library/CloudStorage/Dropbox/Copy of 20260204_CA Cold Storage_Edwina.xlsx",
    )
)

app = FastAPI(title="GoldenGrid Origination OS", version="0.4.0")
app.mount("/static", StaticFiles(directory=APP_ROOT / "static"), name="static")


templates = Jinja2Templates(directory=str(APP_ROOT / "templates"))


SEASONS = ("Winter", "Spring", "Summer", "Fall")
TIME_COLUMNS = {
    "timestamp",
    "datetime",
    "date_time",
    "interval_start",
    "intervalend",
    "start",
    "start_time",
}
DATE_COLUMNS = {"date", "reading_date"}
CLOCK_COLUMNS = {"time", "reading_time"}
KWH_COLUMNS = {"kwh", "kwh_usage", "usage_kwh", "energy_kwh", "consumption"}
KW_COLUMNS = {"kw", "demand_kw", "demand"}
CODE_WORDS = ("ORION", "NOVA", "ATLAS", "PULSE", "HELIX", "VECTOR")


def normalize(value: str) -> str:
    return "".join(char for char in value.lower().strip().replace(" ", "_") if char.isalnum() or char == "_")


def season_for_month(month: int) -> str:
    if month in (12, 1, 2):
        return "Winter"
    if month in (3, 4, 5):
        return "Spring"
    if month in (6, 7, 8):
        return "Summer"
    return "Fall"


def detect_interval_minutes(timestamps: list[datetime]) -> int:
    if len(timestamps) < 2:
        return 60
    timestamps = sorted(timestamps)
    diffs = []
    for first, second in zip(timestamps, timestamps[1:]):
        delta = (second - first).total_seconds() / 60
        if delta > 0:
            diffs.append(delta)
    if not diffs:
        return 60
    interval = statistics.median(diffs)
    if interval <= 0:
        return 60
    return int(round(interval))


def projected_seasonal_curves(overall_curve: list[float]) -> dict[str, list[float]]:
    return {
        "Winter": [
            round(value * (0.62 if 7 <= hour <= 21 else 0.72), 2) for hour, value in enumerate(overall_curve)
        ],
        "Spring": [
            round(value * (0.8 if 8 <= hour <= 20 else 0.74), 2) for hour, value in enumerate(overall_curve)
        ],
        "Summer": [
            round(value * (1.55 if 12 <= hour <= 21 else 1.28), 2) for hour, value in enumerate(overall_curve)
        ],
        "Fall": [
            round(value * (1.02 if 9 <= hour <= 20 else 0.9), 2) for hour, value in enumerate(overall_curve)
        ],
    }


def simulate_battery_shift(curve: list[float], battery_kw: float, battery_hours: float = 2.0) -> list[float]:
    if not curve or battery_kw <= 0:
        return [round(value, 2) for value in curve]

    peak = max(curve) if curve else 0.0
    # Keep dispatch practical: cap effective discharge at ~35% of site peak.
    effective_kw = min(battery_kw, peak * 0.35)
    if effective_kw <= 0:
        return [round(value, 2) for value in curve]

    energy_budget = effective_kw * battery_hours
    after = [float(value) for value in curve]

    # Discharge into highest-load hours first.
    discharge_order = sorted(range(len(after)), key=lambda hour: after[hour], reverse=True)
    remaining_discharge = energy_budget
    for hour in discharge_order:
        if remaining_discharge <= 0:
            break
        discharge = min(effective_kw * 0.7, remaining_discharge, after[hour] * 0.45)
        if discharge <= 0:
            continue
        after[hour] -= discharge
        remaining_discharge -= discharge

    discharged_energy = energy_budget - remaining_discharge
    if discharged_energy <= 0:
        return [round(value, 2) for value in after]

    # Charge in lowest-load hours.
    charge_order = sorted(range(len(after)), key=lambda hour: after[hour])
    remaining_charge = discharged_energy
    for hour in charge_order:
        if remaining_charge <= 0:
            break
        charge = min(effective_kw * 0.65, remaining_charge)
        if charge <= 0:
            continue
        after[hour] += charge
        remaining_charge -= charge

    return [round(max(0.0, value), 2) for value in after]


def build_battery_impact(load_profile: dict, battery_kw: float) -> dict:
    before_overall = [float(value) for value in load_profile.get("overall", [])]
    after_overall = simulate_battery_shift(before_overall, battery_kw)
    before_by_season = {season: [float(value) for value in values] for season, values in load_profile["by_season"].items()}
    after_by_season = {season: simulate_battery_shift(values, battery_kw) for season, values in before_by_season.items()}

    season_labels = list(before_by_season.keys())
    season_before_peaks = [round(max(before_by_season[season]), 2) for season in season_labels]
    season_after_peaks = [round(max(after_by_season[season]), 2) for season in season_labels]

    return {
        "hourly": {
            "labels": load_profile["labels"],
            "before": before_overall,
            "after": after_overall,
            "unit": load_profile.get("unit", "kW"),
        },
        "seasonal": {
            "labels": season_labels,
            "before_peaks": season_before_peaks,
            "after_peaks": season_after_peaks,
            "unit": load_profile.get("unit", "kW"),
        },
        "by_season": {
            season: {
                "before": before_by_season[season],
                "after": after_by_season[season],
            }
            for season in season_labels
        },
    }


def parse_interval_csv(content: bytes) -> tuple[Optional[dict], Optional[dict], list[str]]:
    errors: list[str] = []
    text = content.decode("utf-8-sig", errors="ignore")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return None, None, ["Interval CSV has no headers."]

    normalized = {normalize(name): name for name in reader.fieldnames}

    def find_column(candidates: set[str]) -> Optional[str]:
        for candidate in candidates:
            if candidate in normalized:
                return normalized[candidate]
        return None

    time_col = find_column(TIME_COLUMNS)
    date_col = find_column(DATE_COLUMNS)
    clock_col = find_column(CLOCK_COLUMNS)
    kwh_col = find_column(KWH_COLUMNS)
    kw_col = find_column(KW_COLUMNS)

    if not time_col and not (date_col and clock_col):
        errors.append("Missing timestamp column. Expect a timestamp/datetime column or date + time columns.")
    if not kwh_col and not kw_col:
        errors.append("Missing kWh or kW column. Expect a column like kWh, usage_kWh, or kW.")
    if errors:
        return None, None, errors

    rows = []
    for row in reader:
        if not any(value for value in row.values() if value is not None):
            continue
        try:
            if time_col:
                timestamp = parser.parse(row[time_col])
            else:
                timestamp = parser.parse(f"{row[date_col]} {row[clock_col]}")
        except (ValueError, TypeError):
            continue

        value = None
        if kwh_col and row.get(kwh_col):
            raw = row[kwh_col].replace(",", "").strip()
            value = float(raw) if raw else None
        elif kw_col and row.get(kw_col):
            raw = row[kw_col].replace(",", "").strip()
            value = float(raw) if raw else None
        if value is None:
            continue

        rows.append({"timestamp": timestamp, "kwh": value, "unit": "kwh" if kwh_col else "kw"})

    if len(rows) < 24:
        return None, None, ["Interval CSV needs at least 24 rows to build an hourly curve."]

    timestamps = [row["timestamp"] for row in rows]
    interval_minutes = detect_interval_minutes(timestamps)
    interval_hours = max(interval_minutes / 60, 0.25)

    totals = {season: [0.0] * 24 for season in SEASONS}
    counts = {season: [0] * 24 for season in SEASONS}
    overall_totals = [0.0] * 24
    overall_counts = [0] * 24

    for row in rows:
        timestamp = row["timestamp"]
        season = season_for_month(timestamp.month)
        hour = timestamp.hour
        if row["unit"] == "kw":
            value_kw = row["kwh"]
        else:
            value_kw = row["kwh"] / interval_hours
        totals[season][hour] += value_kw
        counts[season][hour] += 1
        overall_totals[hour] += value_kw
        overall_counts[hour] += 1

    def average_curve(total_list: list[float], count_list: list[int]) -> list[float]:
        return [round(total / count, 2) if count else 0.0 for total, count in zip(total_list, count_list)]

    seasonal_curves = {season: average_curve(totals[season], counts[season]) for season in SEASONS}
    overall_curve = average_curve(overall_totals, overall_counts)

    months_present = {row["timestamp"].month for row in rows}
    if len(months_present) < 4:
        seasonal_curves = projected_seasonal_curves(overall_curve)

    peak_kw = max(overall_curve)
    peak_hour = overall_curve.index(peak_kw)

    season_peaks = {}
    for season, curve in seasonal_curves.items():
        season_peak_kw = max(curve)
        season_peaks[season] = {
            "hour": curve.index(season_peak_kw),
            "kw": season_peak_kw,
        }

    curve_payload = {
        "labels": [str(hour).zfill(2) for hour in range(24)],
        "overall": overall_curve,
        "by_season": seasonal_curves,
        "interval_minutes": interval_minutes,
        "unit": "kW",
    }

    summary = {
        "rows": len(rows),
        "interval_minutes": interval_minutes,
        "peak_hour": peak_hour,
        "peak_kw": peak_kw,
        "season_peaks": season_peaks,
    }

    return curve_payload, summary, []


def match_utility(territory: str) -> Optional[dict]:
    if not territory:
        return None
    territory_lower = territory.lower()
    for utility in UTILITY_INDEX:
        if utility["name"].lower() in territory_lower:
            return utility
    names = [utility["name"] for utility in UTILITY_INDEX]
    match = difflib.get_close_matches(territory, names, n=1, cutoff=0.6)
    if match:
        return next((utility for utility in UTILITY_INDEX if utility["name"] == match[0]), None)
    return None


def infer_state_code(location_line: str, utility_match: Optional[dict]) -> str:
    if utility_match and utility_match.get("state"):
        return str(utility_match["state"]).upper()
    pieces = [part.strip() for part in location_line.split(",") if part.strip()]
    if pieces:
        maybe_state = pieces[-1].upper()
        if len(maybe_state) == 2 and maybe_state.isalpha():
            return maybe_state
    return "US"


def build_case_code(location_line: str, utility_match: Optional[dict]) -> str:
    state_code = infer_state_code(location_line, utility_match)
    word_index = sum(ord(char) for char in location_line) % len(CODE_WORDS)
    stamp = datetime.utcnow().strftime("%m%d%H")
    return f"{CODE_WORDS[word_index]}-{state_code}-{stamp}"


def build_utility_territory_map() -> dict:
    states: dict[str, dict] = {}
    for utility in UTILITY_INDEX:
        state_code = str(utility.get("state") or "").upper()
        if not state_code:
            continue
        bucket = states.setdefault(
            state_code,
            {
                "state_code": state_code,
                "state_name": STATE_NAME_BY_CODE.get(state_code, state_code),
                "utilities": [],
            },
        )
        bucket["utilities"].append(
            {
                "name": utility.get("name"),
                "market": utility.get("market"),
                "territory": utility.get("territory"),
            }
        )

    for state in states.values():
        state["utilities"] = sorted(state["utilities"], key=lambda item: item["name"] or "")

    return states


def build_state_program_map() -> dict:
    utility_by_state: dict[str, set[str]] = {}
    markets_by_state: dict[str, set[str]] = {}
    for utility in UTILITY_INDEX:
        state_code = str(utility.get("state") or "").upper()
        if not state_code:
            continue
        utility_by_state.setdefault(state_code, set()).add(str(utility.get("name") or ""))
        markets_by_state.setdefault(state_code, set()).add(str(utility.get("market") or "").upper())

    state_programs: dict[str, dict] = {}
    for state_code, state_name in STATE_NAME_BY_CODE.items():
        utility_names = utility_by_state.get(state_code, set())
        markets = markets_by_state.get(state_code, set())
        candidates: list[dict] = []

        for program in PROGRAMS:
            program_name = str(program.get("name") or "").strip()
            if not program_name:
                continue

            program_market = str(program.get("market") or "").upper()
            program_state = str(program.get("state") or "").upper()

            if program_state and program_state != state_code:
                continue
            if not program_state and program_market not in {"ANY", *markets}:
                continue

            program_utility = program.get("utility")
            utility_display = ""
            if program_utility:
                if isinstance(program_utility, (list, tuple, set)):
                    utility_values = {str(value) for value in program_utility}
                    if utility_names and utility_values.isdisjoint(utility_names):
                        continue
                    utility_display = ", ".join(sorted(utility_values))
                else:
                    utility_value = str(program_utility)
                    if utility_names and utility_value not in utility_names:
                        continue
                    utility_display = utility_value

            candidates.append(
                {
                    "name": program_name,
                    "source": program.get("source") or "Curated",
                    "url": program.get("url"),
                    "utility": utility_display,
                    "market": program_market or "ANY",
                }
            )

        seen = set()
        deduped = []
        for candidate in candidates:
            key = candidate["name"].lower()
            if key in seen:
                continue
            seen.add(key)
            deduped.append(candidate)

        deduped.sort(key=lambda item: (item["source"], item["name"]))
        state_programs[state_code] = {
            "state_code": state_code,
            "state_name": state_name,
            "programs": deduped,
        }

    return state_programs


def billing_season(month: int) -> str:
    if month in (1, 11, 12):
        return "Winter"
    if month in (2, 3, 4):
        return "Spring"
    if month in (5, 6, 7):
        return "Summer"
    return "Autumn"


def build_monthly_savings(battery_impact: Optional[dict]) -> Optional[dict]:
    if not battery_impact:
        return None

    by_season = battery_impact.get("by_season") or {}
    unit = battery_impact.get("hourly", {}).get("unit", "kW")
    if not by_season:
        return None

    season_peak_before: dict[str, float] = {}
    season_peak_after: dict[str, float] = {}
    season_shift_daily: dict[str, float] = {}
    for season, payload in by_season.items():
        before = [float(value) for value in payload.get("before", [])]
        after = [float(value) for value in payload.get("after", [])]
        if not before or not after:
            continue
        season_peak_before[season] = max(before)
        season_peak_after[season] = max(after)
        season_shift_daily[season] = sum(max(b - a, 0.0) for b, a in zip(before, after))

    if not season_peak_before:
        return None

    demand_rate = {"Winter": 32.99, "Spring": 32.99, "Summer": 36.4, "Autumn": 36.4}
    energy_spread = {"Winter": 0.052, "Spring": 0.052, "Summer": 0.089, "Autumn": 0.089}
    month_labels = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

    before_peak = []
    after_peak = []
    total_savings = []
    demand_savings_series = []
    energy_savings_series = []

    for month in range(1, 13):
        season = billing_season(month)
        before = season_peak_before.get(season, 0.0)
        after = season_peak_after.get(season, before)
        reduction_kw = max(before - after, 0.0)
        days = monthrange(2026, month)[1]
        demand_savings = reduction_kw * demand_rate.get(season, 32.0)
        energy_savings = season_shift_daily.get(season, 0.0) * days * energy_spread.get(season, 0.06)

        before_peak.append(round(before, 2))
        after_peak.append(round(after, 2))
        demand_savings_series.append(round(demand_savings, 2))
        energy_savings_series.append(round(energy_savings, 2))
        total_savings.append(round(demand_savings + energy_savings, 2))

    return {
        "labels": month_labels,
        "before_peak": before_peak,
        "after_peak": after_peak,
        "demand_savings": demand_savings_series,
        "energy_savings": energy_savings_series,
        "total_savings": total_savings,
        "unit": unit,
        "annual_total": round(sum(total_savings), 2),
    }


def generate_model_workbook(
    case_code: str,
    location_line: str,
    interval_curve: Optional[dict],
    interval_summary: Optional[dict],
    screening: dict,
) -> tuple[Optional[str], Optional[str]]:
    def find_openpyxl_python() -> Optional[str]:
        candidates = [
            os.getenv("OPENPYXL_PYTHON"),
            "/opt/anaconda3/bin/python",
            "/usr/bin/python3",
            "python3",
            "python",
        ]
        for candidate in candidates:
            if not candidate:
                continue
            try:
                probe = subprocess.run(
                    [candidate, "-c", "import openpyxl; print(openpyxl.__version__)"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
            except Exception:
                continue
            if probe.returncode == 0:
                return candidate
        return None

    if not MODEL_TEMPLATE_XLSX.exists():
        return None, f"Template not found: {MODEL_TEMPLATE_XLSX}"

    baseline_peak = float(interval_summary["peak_kw"]) if interval_summary else max(screening.get("suggested_kw", 0.0) / 0.35, 120.0)
    avg_peak = baseline_peak * 0.95

    if interval_curve:
        hourly_curve = [float(value) for value in interval_curve.get("overall", [])]
    else:
        hourly_curve = [baseline_peak * factor for factor in (0.4, 0.38, 0.36, 0.35, 0.36, 0.42, 0.5, 0.6, 0.72, 0.82, 0.9, 0.95, 1.0, 1.02, 1.05, 1.1, 1.2, 1.3, 1.35, 1.28, 1.12, 0.95, 0.76, 0.56)]

    daily_kwh = sum(hourly_curve)
    peak_kwh_daily = sum(hourly_curve[16:21]) if len(hourly_curve) >= 21 else daily_kwh * 0.28
    net_usage = round(daily_kwh * 30, 2)
    peak_kwh = round(peak_kwh_daily * 30, 2)
    off_peak_kwh = round(max(net_usage - peak_kwh, 0.0), 2)
    imports = round(net_usage * 1.02, 2)
    exports = round(max(imports - net_usage, 0.0), 2)

    p2 = max(int(round(screening.get("suggested_kw", 0.0))), 20)
    p4 = max(int(round(p2 / 2)), 10)
    p6 = max(int(round(p2 / 3)), 10)

    outfile = GENERATED_DIR / f"{case_code}_{datetime.utcnow().strftime('%Y%m%d%H%M%S')}.xlsx"

    try:
        from openpyxl import load_workbook

        wb = load_workbook(MODEL_TEMPLATE_XLSX)
        inputs = wb["Inputs"] if "Inputs" in wb.sheetnames else None
        if inputs:
            for col in ("C", "D", "E"):
                inputs[f"{col}2"] = 30
                inputs[f"{col}3"] = round(baseline_peak, 2)
                inputs[f"{col}4"] = round(avg_peak, 2)
                inputs[f"{col}10"] = peak_kwh
                inputs[f"{col}11"] = off_peak_kwh
                inputs[f"{col}12"] = net_usage
                inputs[f"{col}13"] = imports
                inputs[f"{col}14"] = exports

            inputs["C26"] = 2
            inputs["D26"] = 4
            inputs["E26"] = 6
            inputs["C27"] = p2
            inputs["D27"] = p4
            inputs["E27"] = p6
            inputs["A45"] = "Generated Case"
            inputs["C45"] = case_code
            inputs["A46"] = "Location"
            inputs["C46"] = location_line

        if ">Summary" in wb.sheetnames:
            summary = wb[">Summary"]
            summary["A1"] = f"{case_code} | {location_line}"

        wb.save(outfile)
        return outfile.name, None
    except Exception:
        python_bin = find_openpyxl_python()
        if not python_bin:
            return None, "Excel export unavailable: openpyxl not found in local Python environments."

        script = r"""
from openpyxl import load_workbook
from pathlib import Path
import sys
template, outfile = Path(sys.argv[1]), Path(sys.argv[2])
case_code, location_line = sys.argv[3], sys.argv[4]
baseline_peak = float(sys.argv[5]); avg_peak = float(sys.argv[6])
peak_kwh = float(sys.argv[7]); off_peak_kwh = float(sys.argv[8]); net_usage = float(sys.argv[9])
imports = float(sys.argv[10]); exports = float(sys.argv[11])
p2 = int(float(sys.argv[12])); p4 = int(float(sys.argv[13])); p6 = int(float(sys.argv[14]))
wb = load_workbook(template)
if "Inputs" in wb.sheetnames:
    ws = wb["Inputs"]
    for col in ("C","D","E"):
        ws[f"{col}2"] = 30
        ws[f"{col}3"] = round(baseline_peak, 2)
        ws[f"{col}4"] = round(avg_peak, 2)
        ws[f"{col}10"] = peak_kwh
        ws[f"{col}11"] = off_peak_kwh
        ws[f"{col}12"] = net_usage
        ws[f"{col}13"] = imports
        ws[f"{col}14"] = exports
    ws["C26"], ws["D26"], ws["E26"] = 2, 4, 6
    ws["C27"], ws["D27"], ws["E27"] = p2, p4, p6
    ws["A45"], ws["C45"] = "Generated Case", case_code
    ws["A46"], ws["C46"] = "Location", location_line
if ">Summary" in wb.sheetnames:
    wb[">Summary"]["A1"] = f"{case_code} | {location_line}"
wb.save(outfile)
"""
        result = subprocess.run(
            [
                python_bin,
                "-c",
                script,
                str(MODEL_TEMPLATE_XLSX),
                str(outfile),
                case_code,
                location_line,
                str(baseline_peak),
                str(avg_peak),
                str(peak_kwh),
                str(off_peak_kwh),
                str(net_usage),
                str(imports),
                str(exports),
                str(p2),
                str(p4),
                str(p6),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            return None, f"Excel export failed: {result.stderr.strip() or 'unknown error'}"
        return outfile.name, None


def utility_matches(program_utility: object, utility_name: str) -> bool:
    if isinstance(program_utility, (list, tuple, set)):
        return utility_name in program_utility
    if isinstance(program_utility, str):
        return utility_name == program_utility
    return False


def program_score(program: dict, state_code: str, market: str, utility_name: str) -> int:
    score = 55
    program_type = str(program.get("type", "")).lower()
    if "incentive" in program_type:
        score += 10
    elif "cost" in program_type:
        score += 8
    elif "revenue" in program_type:
        score += 7

    if str(program.get("market", "")).upper() == market.upper():
        score += 12
    if str(program.get("state", "")).upper() == state_code.upper():
        score += 14

    program_utility = program.get("utility")
    if program_utility and utility_matches(program_utility, utility_name):
        score += 18

    if program.get("url"):
        score += 5
    if str(program.get("status", "")).lower().startswith("verified"):
        score += 4
    return max(40, min(score, 99))


def select_real_programs(state_code: str, market: str, utility_name: str, limit: int = 6) -> list[dict]:
    candidates: list[dict] = []
    for program in PROGRAMS:
        program_market = str(program.get("market", "")).upper()
        if program_market and program_market not in ("ANY", market.upper()):
            continue

        program_state = str(program.get("state", "")).upper()
        if program_state and program_state != state_code.upper():
            continue

        program_utility = program.get("utility")
        if program_utility and not utility_matches(program_utility, utility_name):
            continue

        candidates.append(
            {
                "name": program.get("name"),
                "source": program.get("source") or "Curated",
                "url": program.get("url"),
                "benefit": program.get("benefit") or "Program available.",
                "score": program_score(program, state_code, market, utility_name),
            }
        )

    candidates.sort(key=lambda item: (item["score"], bool(item.get("url"))), reverse=True)

    seen = set()
    selected = []
    for item in candidates:
        key = str(item["name"]).strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        selected.append(item)
        if len(selected) >= limit:
            break
    return selected


def build_product_cases() -> list[dict]:
    labels = [str(hour).zfill(2) for hour in range(24)]
    base_cases = [
        {
            "code_name": "ORION-TX-01",
            "site_name": "Texas QSR Cluster",
            "location": "Dallas-Fort Worth, TX",
            "utility_name": "Oncor",
            "market": "ERCOT",
            "state_code": "TX",
            "status": "Proceed",
            "suggested_kw": 920,
            "suggested_mwh": 1.84,
            "peak_hour": 18,
            "hourly_curve": [
                220,
                210,
                205,
                200,
                210,
                240,
                290,
                350,
                410,
                460,
                500,
                520,
                540,
                560,
                580,
                610,
                690,
                790,
                860,
                820,
                720,
                580,
                440,
                310,
            ],
            "decision_scores": [91, 79, 66, 87, 73],
        },
        {
            "code_name": "NOVA-CA-02",
            "site_name": "Cold Storage Portfolio",
            "location": "Central Valley, CA",
            "utility_name": "PG&E",
            "market": "CAISO",
            "state_code": "CA",
            "status": "Proceed",
            "suggested_kw": 1300,
            "suggested_mwh": 2.6,
            "peak_hour": 17,
            "hourly_curve": [
                300,
                285,
                280,
                275,
                285,
                310,
                360,
                430,
                510,
                590,
                660,
                710,
                750,
                790,
                830,
                900,
                960,
                1020,
                980,
                920,
                820,
                700,
                560,
                420,
            ],
            "decision_scores": [86, 93, 61, 82, 69],
        },
        {
            "code_name": "ATLAS-NY-03",
            "site_name": "Urban Office + Retail",
            "location": "New York City, NY",
            "utility_name": "Con Edison",
            "market": "NYISO",
            "state_code": "NY",
            "status": "Proceed",
            "suggested_kw": 760,
            "suggested_mwh": 1.52,
            "peak_hour": 16,
            "hourly_curve": [
                180,
                170,
                165,
                160,
                170,
                210,
                250,
                300,
                350,
                390,
                430,
                470,
                510,
                550,
                590,
                650,
                710,
                700,
                660,
                590,
                500,
                410,
                330,
                250,
            ],
            "decision_scores": [78, 74, 89, 69, 83],
        },
    ]

    cases = []
    for item in base_cases:
        programs = select_real_programs(item["state_code"], item["market"], item["utility_name"], limit=6)
        incentive_labels = [program["name"] for program in programs[:4]]
        incentive_scores = [program["score"] for program in programs[:4]]

        overall = item["hourly_curve"]
        by_season = {
            "Winter": [round(value * (0.62 if 7 <= hour <= 21 else 0.72), 1) for hour, value in enumerate(overall)],
            "Spring": [round(value * (0.8 if 8 <= hour <= 20 else 0.74), 1) for hour, value in enumerate(overall)],
            "Summer": [round(value * (1.55 if 12 <= hour <= 21 else 1.28), 1) for hour, value in enumerate(overall)],
            "Fall": [round(value * (1.02 if 9 <= hour <= 20 else 0.9), 1) for hour, value in enumerate(overall)],
        }

        battery_impact = build_battery_impact(
            {
                "labels": labels,
                "overall": overall,
                "by_season": by_season,
                "unit": "kW",
            },
            item["suggested_kw"],
        )

        cases.append(
            {
                "code_name": item["code_name"],
                "site_name": item["site_name"],
                "location": item["location"],
                "utility": f"{item['utility_name']} · {item['market']} · {item['state_code']}",
                "utility_name": item["utility_name"],
                "market": item["market"],
                "state_code": item["state_code"],
                "status": item["status"],
                "suggested_kw": item["suggested_kw"],
                "suggested_mwh": item["suggested_mwh"],
                "peak_hour": item["peak_hour"],
                "decision_snapshot": {
                    "labels": ["Site Fit", "Economics", "Grid Access", "Revenue Stack", "Execution"],
                    "scores": item["decision_scores"],
                },
                "load_profile": {
                    "labels": labels,
                    "overall": overall,
                    "by_season": by_season,
                    "unit": "kW",
                },
                "battery_impact": battery_impact,
                "monthly_savings": build_monthly_savings(battery_impact),
                "incentive_profile": {
                    "labels": incentive_labels,
                    "scores": incentive_scores,
                },
                "diligence_profile": {
                    "labels": ["Tariff validation", "Interconnection screen", "Customer credit", "IC memo"],
                    "progress": [92, 78, 70, 58],
                },
                "top_programs": programs,
                "next_actions": ["Tariff validation", "Interconnection screen", "Customer credit", "IC memo"],
            }
        )
    return cases


SAMPLE_RESULT_CASES = build_product_cases()
UTILITY_TERRITORY_MAP = build_utility_territory_map()
STATE_PROGRAM_MAP = build_state_program_map()


def build_screening_payload(
    location_line: str,
    utility_match: Optional[dict],
    interval_curve: Optional[dict],
    interval_summary: Optional[dict],
    programs: list[dict],
) -> dict:
    has_interval = interval_summary is not None
    incentive_count = len(programs)
    suggested_kw = round((interval_summary["peak_kw"] * 0.35), 1) if interval_summary else 0.0
    suggested_mwh = round((suggested_kw * 2) / 1000, 2) if suggested_kw else 0.0

    state_code = infer_state_code(location_line, utility_match)

    site_fit = 90 if has_interval else 58
    economics = min(95, 52 + incentive_count * 7 + (10 if has_interval else 0))
    grid_access = min(94, (76 if utility_match else 49) + (6 if incentive_count >= 3 else 0))
    revenue_stack = min(93, 48 + incentive_count * 8 + (4 if utility_match else 0) + (5 if has_interval else 0))
    execution = min(91, (72 if utility_match else 55) + (9 if has_interval else 0) - (4 if incentive_count == 0 else 0))

    top_programs = []
    for program in programs[:6]:
        top_programs.append(
            {
                "name": program.get("name"),
                "source": program.get("source") or "Curated",
                "url": program.get("url"),
                "benefit": program.get("benefit") or "Program available.",
                "type": program.get("type") or "Program",
            }
        )

    incentive_labels = [program["name"] for program in top_programs[:4]]
    incentive_scores = []
    for index, program in enumerate(programs[:4]):
        kind = str(program.get("type", "")).lower()
        base = 70
        if "incentive" in kind:
            base = 90
        elif "revenue" in kind:
            base = 82
        elif "cost" in kind:
            base = 84
        incentive_scores.append(max(46, base - index * 6))

    if not incentive_labels:
        incentive_labels = ["No matched incentives yet"]
        incentive_scores = [40]

    battery_impact = None
    if interval_curve:
        battery_impact = build_battery_impact(interval_curve, suggested_kw)
    monthly_savings = build_monthly_savings(battery_impact)

    return {
        "case_code": build_case_code(location_line, utility_match),
        "selected_state": state_code,
        "suggested_kw": suggested_kw,
        "suggested_mwh": suggested_mwh,
        "decision_snapshot": {
            "labels": ["Site Fit", "Economics", "Grid Access", "Revenue Stack", "Execution"],
            "scores": [site_fit, economics, grid_access, revenue_stack, execution],
        },
        "incentive_profile": {
            "labels": incentive_labels,
            "scores": incentive_scores,
        },
        "diligence_profile": {
            "labels": ["Tariff validation", "Interconnection screen", "Customer credit", "IC memo"],
            "progress": [
                90 if has_interval else 55,
                80 if utility_match else 52,
                66,
                60 if has_interval and incentive_count else 42,
            ],
        },
        "top_programs": top_programs,
        "battery_impact": battery_impact,
        "monthly_savings": monthly_savings,
        "has_interval_curve": interval_curve is not None,
    }


@app.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "utility_names": UTILITY_NAMES,
            "benefits": BENEFITS,
            "sample_cases": SAMPLE_RESULT_CASES,
            "utility_map_data": UTILITY_TERRITORY_MAP,
            "state_program_map": STATE_PROGRAM_MAP,
        },
    )


@app.post("/submit", response_class=HTMLResponse)
async def submit(
    request: Request,
    location_line: str = Form(...),
    bill_file: UploadFile = File(...),
    utility_territory: Optional[str] = Form(None),
    company_name: Optional[str] = Form(None),
    contact_name: Optional[str] = Form(None),
    email: Optional[str] = Form(None),
    phone: Optional[str] = Form(None),
    interval_file: Optional[UploadFile] = File(None),
) -> HTMLResponse:
    saved_filename = None
    interval_curve = None
    interval_summary = None
    interval_notes: list[str] = []

    bill_content = None
    if bill_file and bill_file.filename:
        timestamp = datetime.utcnow().strftime("%Y%m%d%H%M%S")
        safe_name = bill_file.filename.replace("/", "_").replace("\\", "_")
        saved_filename = f"{timestamp}_{safe_name}"
        dest = UPLOAD_DIR / saved_filename
        bill_content = await bill_file.read()
        dest.write_bytes(bill_content)

    interval_content = None
    interval_filename = None
    if interval_file and interval_file.filename:
        interval_content = await interval_file.read()
        interval_filename = interval_file.filename
    elif bill_content and bill_file and bill_file.filename.lower().endswith(".csv"):
        interval_content = bill_content
        interval_filename = bill_file.filename

    if interval_content and interval_filename:
        if interval_filename.lower().endswith(".csv"):
            interval_curve, interval_summary, interval_notes = parse_interval_csv(interval_content)
        else:
            interval_notes.append("Interval data must be CSV to build hourly curves.")

    utility_match = match_utility(utility_territory or "")
    programs, incentive_notes = await get_programs(location_line, utility_match)
    screening = build_screening_payload(location_line, utility_match, interval_curve, interval_summary, programs)
    workbook_filename, workbook_note = generate_model_workbook(
        screening["case_code"], location_line, interval_curve, interval_summary, screening
    )

    payload = {
        "location_line": location_line,
        "utility_territory": utility_territory,
        "company_name": company_name,
        "contact_name": contact_name,
        "email": email,
        "phone": phone,
        "bill_filename": saved_filename,
    }

    return templates.TemplateResponse(
        "submitted.html",
        {
            "request": request,
            "data": payload,
            "interval_curve": interval_curve,
            "interval_summary": interval_summary,
            "interval_notes": interval_notes,
            "utility_match": utility_match,
            "programs": programs,
            "benefits": BENEFITS,
            "incentive_notes": incentive_notes,
            "screening": screening,
            "utility_map_data": UTILITY_TERRITORY_MAP,
            "state_program_map": STATE_PROGRAM_MAP,
            "workbook_filename": workbook_filename,
            "workbook_note": workbook_note,
        },
    )


@app.get("/download/{filename}")
async def download_generated_model(filename: str) -> FileResponse:
    safe_name = Path(filename).name
    file_path = GENERATED_DIR / safe_name
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Workbook not found.")
    return FileResponse(
        file_path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=safe_name,
    )


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}
