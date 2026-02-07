from __future__ import annotations

import os
from typing import Any, Optional
from urllib.parse import quote

import httpx

from app.data.incentives import PROGRAMS, STATE_CODE_BY_NAME, STATE_NAME_BY_CODE


def resolve_state_code(city_state: str | None, utility_match: dict | None) -> Optional[str]:
    if utility_match and utility_match.get("state"):
        return utility_match["state"]
    if not city_state:
        return None
    parts = [part.strip() for part in city_state.split(",") if part.strip()]
    if parts:
        candidate = parts[-1]
        if len(candidate) == 2:
            return candidate.upper()
        lookup = STATE_CODE_BY_NAME.get(candidate.lower())
        if lookup:
            return lookup
    return None


def resolve_place(city_state: str | None, utility_match: dict | None) -> Optional[str]:
    state_code = resolve_state_code(city_state, utility_match)
    if state_code and state_code in STATE_NAME_BY_CODE:
        return STATE_NAME_BY_CODE[state_code]
    if city_state:
        return city_state.strip()
    return None


def normalize_dsire_programs(payload: Any) -> list[dict]:
    if payload is None:
        return []
    candidates: list[dict] = []
    if isinstance(payload, list):
        candidates = [item for item in payload if isinstance(item, dict)]
    elif isinstance(payload, dict):
        for key in ("programs", "results", "data", "items"):
            if isinstance(payload.get(key), list):
                candidates = [item for item in payload[key] if isinstance(item, dict)]
                break
    programs: list[dict] = []
    for item in candidates:
        name = item.get("name") or item.get("program_name") or item.get("title")
        if not name:
            continue
        programs.append(
            {
                "name": name,
                "benefit": item.get("summary")
                or item.get("description")
                or item.get("incentive_descr")
                or "DSIRE program details available.",
                "type": item.get("program_type") or item.get("type") or "Policy/Incentive",
                "category": item.get("category") or "State/Utility",
                "source": "DSIRE",
                "url": item.get("url") or item.get("web_url") or item.get("link"),
            }
        )
    return programs


async def fetch_dsire_programs(state_code: Optional[str]) -> list[dict]:
    dsire_url = os.getenv("DSIRE_API_URL")
    if not dsire_url:
        return []
    dsire_key = os.getenv("DSIRE_API_KEY")
    headers = {"Accept": "application/json"}
    if dsire_key:
        headers["Authorization"] = f"Bearer {dsire_key}"
    params = {}
    if state_code:
        params["state"] = state_code
    params["technology"] = "Energy Storage"
    timeout = httpx.Timeout(12.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.get(dsire_url, params=params, headers=headers)
        response.raise_for_status()
        payload = response.json()
    return normalize_dsire_programs(payload)


def normalize_openei_programs(payload: Any) -> list[dict]:
    if not isinstance(payload, dict):
        return []
    bindings = payload.get("results", {}).get("bindings", [])
    programs: list[dict] = []
    for item in bindings:
        name = item.get("incentive_name", {}).get("value")
        if not name:
            continue
        programs.append(
            {
                "name": name,
                "benefit": item.get("incentive_descr", {}).get("value")
                or "Utility incentive details available on OpenEI.",
                "type": item.get("incentive_type", {}).get("value") or "Utility incentive",
                "category": "Utility/State",
                "source": "OpenEI",
                "url": item.get("incentive_page", {}).get("value"),
            }
        )
    return programs


async def fetch_openei_programs(place: Optional[str]) -> list[dict]:
    api_key = os.getenv("OPENEI_API_KEY")
    if not api_key or not place:
        return []
    encoded_place = quote(place)
    url = f"https://openei.org/services/api/place/{encoded_place}/incentives/v1"
    params = {
        "api_key": api_key,
        "format": "json",
        "sectors[]": ["commercial", "industrial"],
        "categories[]": ["state", "local", "federal"],
        "active": "yes",
        "limit": 20,
    }
    timeout = httpx.Timeout(12.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.get(url, params=params)
        response.raise_for_status()
        payload = response.json()
    return normalize_openei_programs(payload)


def merge_programs(primary: list[dict], fallback: list[dict]) -> list[dict]:
    merged: list[dict] = []
    seen = set()
    for program in primary + fallback:
        key = (program.get("name", "").lower(), program.get("source", ""))
        if key in seen:
            continue
        seen.add(key)
        merged.append(program)
    return merged


def filter_curated_programs(
    utility_match: dict | None, state_code: Optional[str], market: Optional[str]
) -> list[dict]:
    filtered: list[dict] = []
    utility_name = utility_match.get("name") if utility_match else None
    for program in PROGRAMS:
        program_utility = program.get("utility")
        if program_utility:
            if utility_name:
                if isinstance(program_utility, (list, tuple, set)):
                    if utility_name not in program_utility:
                        continue
                elif utility_name != program_utility:
                    continue
            else:
                program_state = program.get("state")
                if not state_code or (program_state and program_state != state_code):
                    continue
                program = {**program, "utility_note": "Utility territory not specified; showing state programs."}
        program_market = program.get("market")
        if program_market:
            if market and program_market not in ("ANY", market):
                continue
        program_state = program.get("state")
        if program_state:
            if not state_code:
                continue
            if program_state != state_code:
                continue
        filtered.append(program)
    return filtered


async def get_programs(city_state: str | None, utility_match: dict | None) -> tuple[list[dict], list[str]]:
    notes: list[str] = []
    state_code = resolve_state_code(city_state, utility_match)
    place = resolve_place(city_state, utility_match)
    market = utility_match.get("market") if utility_match else None

    dsire_programs = []
    openei_programs = []

    try:
        dsire_programs = await fetch_dsire_programs(state_code)
    except httpx.HTTPError as exc:
        notes.append(f"DSIRE lookup failed: {exc.__class__.__name__}.")

    try:
        openei_programs = await fetch_openei_programs(place)
    except httpx.HTTPError as exc:
        notes.append(f"OpenEI lookup failed: {exc.__class__.__name__}.")

    if not os.getenv("DSIRE_API_URL"):
        notes.append("DSIRE API not configured. Set DSIRE_API_URL to enable live DSIRE programs.")
    if not os.getenv("OPENEI_API_KEY"):
        notes.append("OpenEI API key not configured. Set OPENEI_API_KEY to enable utility incentives.")

    curated = filter_curated_programs(utility_match, state_code, market)
    merged = merge_programs(dsire_programs + openei_programs, curated)
    return merged, notes
