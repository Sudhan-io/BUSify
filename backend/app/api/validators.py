"""
Shared request validation, timezone, escaping, and redaction helpers for API routes.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException, status

from backend.app.core.data.synthetic_generator import AREAS_CONFIG

try:
    IST_TZ = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:
    IST_TZ = timezone(timedelta(hours=5, minutes=30), name="IST")

VALID_SCENARIOS = frozenset({"REGULAR", "EXAM_DAY", "PLACEMENT_DRIVE", "MONSOON_RAIN"})
VALID_SLOTS = frozenset({"morning", "evening"})
VALID_DIRECTIONS = frozenset({"MORNING_PICKUP", "EVENING_DROP"})
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def today_ist_str() -> str:
    return datetime.now(tz=IST_TZ).date().isoformat()


def parse_iso_date(date_str: str | None, *, default_today: bool = True) -> str:
    """Validates strict YYYY-MM-DD date string or returns today's IST date when omitted."""
    if date_str is None or not date_str.strip():
        if default_today:
            return today_ist_str()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Date is required in YYYY-MM-DD format.",
        )
    cleaned = date_str.strip()
    if not _DATE_RE.match(cleaned):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid date '{cleaned}'. Expected YYYY-MM-DD.",
        )
    try:
        parsed = datetime.strptime(cleaned, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid calendar date '{cleaned}'. Expected valid YYYY-MM-DD.",
        )
    return parsed.isoformat()


def validate_area_id(area_id: str | None) -> str | None:
    if area_id is None:
        return None
    cleaned = area_id.strip().upper()
    if cleaned not in AREAS_CONFIG:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Unknown area_id '{area_id}'. Valid areas: {sorted(AREAS_CONFIG.keys())}",
        )
    return cleaned


def validate_scenario(scenario: str | None) -> str:
    cleaned = (scenario or "REGULAR").strip().upper()
    if cleaned not in VALID_SCENARIOS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid scenario '{scenario}'. Valid scenarios: {sorted(VALID_SCENARIOS)}",
        )
    return cleaned


def validate_slot(slot: str | None) -> str:
    cleaned = (slot or "morning").strip().lower()
    if cleaned not in VALID_SLOTS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid slot '{slot}'. Valid slots: {sorted(VALID_SLOTS)}",
        )
    return cleaned


def validate_direction(direction: str | None) -> str:
    cleaned = (direction or "MORNING_PICKUP").strip().upper()
    if cleaned not in VALID_DIRECTIONS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid direction '{direction}'. Valid directions: {sorted(VALID_DIRECTIONS)}",
        )
    return cleaned


def validate_coords(lat: float | None, lon: float | None) -> tuple[float, float] | None:
    if lat is None and lon is None:
        return None
    if lat is None or lon is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Both campus_lat and campus_lng must be provided together.",
        )
    if not (math.isfinite(lat) and math.isfinite(lon)):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Coordinates must be finite numbers.",
        )
    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Coordinates out of bounds (lat [-90, 90], lon [-180, 180]).",
        )
    return (lat, lon)


def escape_like(term: str) -> str:
    """Escapes SQL LIKE wildcards (\\, %, _) for use with escape='\\\\'."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def sanitize_csv_cell(val: str, max_len: int = 128) -> str:
    """Truncates and neutralizes CSV formula-injection prefixes."""
    cleaned = (val or "").strip()[:max_len]
    if cleaned.startswith(_FORMULA_PREFIXES):
        return f"'{cleaned}"
    return cleaned


def mask_phone(phone: str | None) -> str:
    if not phone or phone == "N/A":
        return "N/A"
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) < 4:
        return "Hidden (login required)"
    return f"******{digits[-4:]}"


def is_admin_user(user: dict | None) -> bool:
    return bool(user and user.get("role") in ("admin", "transport_officer"))
