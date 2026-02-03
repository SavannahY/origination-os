from __future__ import annotations

import csv
import difflib
import io
import os
import statistics
from datetime import datetime
from pathlib import Path
from typing import Optional

from dateutil import parser
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.data.incentives import BENEFITS, SAMPLE_CUSTOMERS, UTILITY_INDEX, UTILITY_NAMES
from app.services.incentives import get_programs

APP_ROOT = Path(__file__).resolve().parent
UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", "/tmp/energy_storage_uploads"))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Origination OS", version="0.2.0")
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


@app.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "sample_customers": SAMPLE_CUSTOMERS,
            "utility_names": UTILITY_NAMES,
            "benefits": BENEFITS,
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
        },
    )


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}
