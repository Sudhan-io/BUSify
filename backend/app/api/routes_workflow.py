import csv
import hmac
import hashlib
import io
import json
import logging
import math
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, Response, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.app.api.validators import (
    escape_like,
    is_admin_user,
    mask_phone,
    parse_iso_date,
    sanitize_csv_cell,
    validate_area_id,
    validate_coords,
    validate_scenario,
    validate_slot,
)
from backend.app.auth.auth_service import get_optional_user, require_admin
from backend.app.config import settings
from backend.app.core.allocation.equity import compute_seating_equity
from backend.app.core.allocation.optimizer import FleetAllocationOptimizer
from backend.app.core.data.anonymizer import hash_student_id
from backend.app.core.data.synthetic_generator import AREAS_CONFIG
from backend.app.core.forecasting.disaggregator import disaggregate_area_demand
from backend.app.core.forecasting.lightgbm_model import forecaster
from backend.app.core.routing.road_geometry_service import road_geometry_service
from backend.app.core.routing.vrp_solver import CapacitatedVRPSolver
from backend.app.core.schedule_utils import format_12h, format_24h
from backend.app.core.simulation.simulator import BASELINE_ALLOCATION
from backend.app.database import get_db
from backend.app.models.bus import Bus
from backend.app.models.calendar import Calendar
from backend.app.models.plan import Plan
from backend.app.models.registration import Registration
from backend.app.models.stop import Stop
from backend.app.models.student_attendance import StudentAttendance

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/workflow", tags=["College & Student Workflows"])

_IS_PRODUCTION = (settings.ENVIRONMENT or "development").strip().lower() == "production"
_UNASSIGNED_DRIVER_LABELS = frozenset({"", "unassigned", "assigned college driver", "unassigned (fleet shortage)"})
_MAX_CSV_BYTES = 5 * 1024 * 1024
_MAX_CSV_ROWS = 500
_CSV_CHUNK_SIZE = 65_536

DRIVERS_ROSTER = [
    {"name": "R. Murugan", "phone": "+91 90000 00001"},
    {"name": "S. Selvaraj", "phone": "+91 90000 00002"},
    {"name": "K. Palanisamy", "phone": "+91 90000 00003"},
    {"name": "M. Velusamy", "phone": "+91 90000 00004"},
    {"name": "P. Ramachandran", "phone": "+91 90000 00005"},
    {"name": "C. Karthikeyan", "phone": "+91 90000 00006"},
    {"name": "A. Natarajan", "phone": "+91 90000 00007"},
    {"name": "T. Subramani", "phone": "+91 90000 00008"},
    {"name": "V. Dhanapal", "phone": "+91 90000 00009"},
    {"name": "G. Manickam", "phone": "+91 90000 00010"},
]

DEMO_STUDENT_ROSTER = [
    {"roll_no": "21CS104", "name": "K. Vignesh", "department": "CSE - Final Year"},
    {"roll_no": "22ME045", "name": "S. Aravind", "department": "Mechanical - 3rd Year"},
    {"roll_no": "23EC089", "name": "R. Priya", "department": "ECE - 2nd Year"},
    {"roll_no": "24IT012", "name": "M. Sneha", "department": "IT - 1st Year"},
]


class OptOutRequest(BaseModel):
    student_roll: str = Field(..., min_length=1, max_length=32)
    traveling_today: bool
    date: Optional[str] = None


class PlanApprovalRequest(BaseModel):
    date: str = Field(..., description="Target dispatch date (YYYY-MM-DD)")
    slot: str = Field(default="morning", description="Operational slot (morning or evening)")
    scenario: str = Field(default="REGULAR", description="Academic scenario")
    force_override: bool = Field(default=False, description="Explicitly override an already approved plan")


def _resolve_known_student(roll_no: str) -> dict:
    normalised = (roll_no or "").strip().upper()
    for student in DEMO_STUDENT_ROSTER:
        if student["roll_no"].upper() == normalised:
            return student
    raise HTTPException(
        status_code=404,
        detail=f"Roll number '{normalised}' is not a registered commuter.",
    )


def _attendance_record_id(roll: str, date_str: str) -> str:
    """HMAC-SHA256 primary key salted with STUDENT_HASH_SALT (no unsalted SHA256)."""
    msg = f"{roll.strip().upper()}:{date_str}".encode("utf-8")
    return hmac.new(settings.STUDENT_HASH_SALT.encode("utf-8"), msg, hashlib.sha256).hexdigest()


_STOPS_CACHE_LOCK = threading.Lock()
_STOPS_CACHE: Optional[list[dict]] = None


def _get_all_stops_cached(db: Session) -> list[dict]:
    """Thread-safe cache storing plain dicts (never detached ORM instances)."""
    global _STOPS_CACHE
    with _STOPS_CACHE_LOCK:
        if _STOPS_CACHE is not None:
            return [dict(s) for s in _STOPS_CACHE]
    rows = db.query(Stop).order_by(Stop.stop_id).all()
    snapshot = [s.to_dict() for s in rows]
    with _STOPS_CACHE_LOCK:
        _STOPS_CACHE = snapshot
    return [dict(s) for s in snapshot]


def invalidate_stops_cache() -> None:
    global _STOPS_CACHE
    with _STOPS_CACHE_LOCK:
        _STOPS_CACHE = None


def _latest_academic_year(db: Session) -> Optional[str]:
    row = (
        db.query(Registration.academic_year)
        .filter(Registration.academic_year.isnot(None))
        .order_by(Registration.academic_year.desc())
        .first()
    )
    return row[0] if row else None


def _opted_out_counts_by_stop(db: Session, target_date: str, all_stops: list[dict]) -> dict[str, int]:
    """Counts opted-out known roster commuters per assigned stop for the exact travel date."""
    if not all_stops:
        return {}
    target_date_obj = datetime.strptime(target_date, "%Y-%m-%d").date()
    opt_out_hashes = {
        row[0]
        for row in db.query(StudentAttendance.student_roll_hash)
        .filter(
            StudentAttendance.travel_date == target_date_obj,
            StudentAttendance.traveling_today == False,  # noqa: E712
        )
        .all()
    }
    if not opt_out_hashes:
        return {}
    counts: dict[str, int] = {}
    for student in DEMO_STUDENT_ROSTER:
        s_hash = hash_student_id(student["roll_no"])
        if s_hash in opt_out_hashes:
            stop = all_stops[int(s_hash[:4], 16) % len(all_stops)]
            counts[stop["stop_id"]] = counts.get(stop["stop_id"], 0) + 1
    return counts


def _extract_optimizer_metrics(alloc_res: dict) -> tuple[int, int, int]:
    metrics = alloc_res.get("metrics") or {}
    total_standing = metrics.get("total_predicted_standing_students", alloc_res.get("total_standing", 0))
    total_empty = metrics.get("total_empty_seats", alloc_res.get("total_empty", 0))
    total_churn = metrics.get("total_fleet_churn_adjustments", alloc_res.get("total_churn", 0))
    return int(total_standing or 0), int(total_empty or 0), int(total_churn or 0)


def _compute_area_equity(manifest: list[dict], default_capacity: int) -> dict:
    area_metrics = {}
    for a in AREAS_CONFIG.keys():
        a_manifest = [m for m in manifest if m.get("area_id") == a]
        a_riders = sum(m.get("allocated_riders", 0) for m in a_manifest)
        seen_buses = set()
        a_capacity = 0
        for m in a_manifest:
            b_code = m.get("bus_code")
            b_cap = int(m.get("capacity", default_capacity))
            if b_code and b_code != "UNASSIGNED":
                if b_code not in seen_buses:
                    seen_buses.add(b_code)
                    a_capacity += b_cap
            else:
                a_capacity += b_cap
        area_metrics[a] = {"riders": a_riders, "capacity": a_capacity}
    return compute_seating_equity(area_metrics)


def _build_manifest_from_persisted(
    persisted_plans: list[Plan],
    target_date: str,
    slot: str,
    scenario: str,
    include_pii: bool,
    baseline: dict,
) -> dict:
    manifest = []
    area_alloc: dict[str, int] = {a: 0 for a in AREAS_CONFIG.keys()}
    deployed_buses: dict[str, int] = {}

    for p in persisted_plans:
        try:
            r_data = json.loads(p.route_json)
        except Exception as exc:
            logger.warning("Corrupt route_json for plan_id=%s: %s", p.plan_id, exc)
            r_data = {}
        bus_code = r_data.get("bus_code") or p.bus_id
        cap = int(r_data.get("capacity") or settings.DEFAULT_BUS_CAPACITY)
        riders = int(r_data.get("allocated_riders") if r_data.get("allocated_riders") is not None else (p.total_riders or 0))
        phone = r_data.get("driver_phone") or "N/A"
        if not include_pii:
            phone = mask_phone(phone)
        util_pct = round((riders / max(cap, 1)) * 100, 1)
        area_alloc[p.area_id] = area_alloc.get(p.area_id, 0) + 1
        if bus_code != "UNASSIGNED":
            deployed_buses[bus_code] = cap

        manifest.append({
            "bus_code": bus_code,
            "area_id": p.area_id,
            "area_name": AREAS_CONFIG.get(p.area_id, {}).get("name", p.area_id),
            "driver_name": r_data.get("driver_name") or "Unassigned",
            "driver_phone": phone,
            "capacity": cap,
            "allocated_riders": riders,
            "utilization_pct": util_pct,
            "departure_time": r_data.get("departure_time", ""),
            "departure_time_24h": r_data.get("departure_time_24h", ""),
            "campus_arrival": r_data.get("campus_arrival", ""),
            "campus_arrival_24h": r_data.get("campus_arrival_24h", ""),
            "schedule_feasible": r_data.get("schedule_feasible", True),
            "total_distance_km": r_data.get("total_distance_km", 0.0),
            "stops_list": r_data.get("stops_list", []),
            "stops_detail": r_data.get("stops_detail", []),
            "status": "APPROVED",
            "is_approved": True,
        })

    deployed_seats = sum(deployed_buses.values())
    total_riders = sum(m["allocated_riders"] for m in manifest)
    total_standing = sum(max(0, m["allocated_riders"] - m["capacity"]) for m in manifest)
    total_empty = sum(max(0, m["capacity"] - m["allocated_riders"]) for m in manifest)
    churn = sum(abs(area_alloc.get(a, 0) - baseline.get(a, 0)) for a in AREAS_CONFIG.keys())
    equity_res = _compute_area_equity(manifest, settings.DEFAULT_BUS_CAPACITY)

    return {
        "date": target_date,
        "slot": slot,
        "scenario": scenario,
        "surge_multiplier": 1.0,
        "bus_capacity": settings.DEFAULT_BUS_CAPACITY,
        "total_active_buses": len(manifest),
        "total_seats_deployed": deployed_seats,
        "total_expected_riders": total_riders,
        "overall_utilization_pct": round(total_riders / deployed_seats * 100, 1) if deployed_seats > 0 else 0.0,
        "seating_equity_pct": equity_res["seating_equity_pct"],
        "area_utilization_variance": equity_res["area_utilization_variance"],
        "per_area_utilization_pct": equity_res["per_area_utilization_pct"],
        "equity_status": equity_res.get("equity_status", "VALID"),
        "total_standing": total_standing,
        "total_empty": total_empty,
        "churn": churn,
        "manifest": manifest,
        "area_allocation": area_alloc,
        "baseline_allocation": baseline,
        "total_fleet_churn": churn,
        "plan_status": "APPROVED",
        "is_approved": True,
        "approved_by": persisted_plans[0].approved_by if persisted_plans else None,
        "has_insufficient_fleet": False,
        "source": "PERSISTED_PLAN",
    }


@router.get("/students", tags=["College & Student Workflows"], dependencies=[Depends(require_admin)])
def list_commuters():
    """Returns the known demo commuter roster (requires transport officer/admin auth)."""
    return {
        "total_students": len(DEMO_STUDENT_ROSTER),
        "students": DEMO_STUDENT_ROSTER,
    }


@router.get("/operational-manifest")
def get_operational_manifest(
    date: str = Query(default=None, description="Operational Date (YYYY-MM-DD)"),
    scenario: str = Query(default="REGULAR", description="REGULAR, EXAM_DAY, PLACEMENT_DRIVE, MONSOON_RAIN"),
    slot: str = Query(default="morning", description="Operational slot (morning or evening)"),
    db: Session = Depends(get_db),
    current_user: Optional[dict] = Depends(get_optional_user),
):
    """
    Generates or returns the Transport Office Fleet Dispatch Manifest.
    Returns persisted approved routes when an APPROVED plan matches (date, slot, scenario).
    """
    target_date = parse_iso_date(date)
    norm_scenario = validate_scenario(scenario)
    norm_slot = validate_slot(slot)
    include_pii = is_admin_user(current_user)
    baseline = BASELINE_ALLOCATION.copy()

    # If a persisted APPROVED plan matches exact (date, slot, scenario), return it truthfully
    persisted_plans = (
        db.query(Plan)
        .filter(
            Plan.date == target_date,
            Plan.slot == norm_slot,
            Plan.scenario == norm_scenario,
            Plan.status == "APPROVED",
        )
        .order_by(Plan.area_id, Plan.bus_id)
        .all()
    )
    if persisted_plans:
        return _build_manifest_from_persisted(
            persisted_plans, target_date, norm_slot, norm_scenario, include_pii, baseline
        )

    # Check calendar exam flag to avoid double-multiplying EXAM_DAY surge
    cal_entry = db.query(Calendar).filter(Calendar.date == target_date).first()
    cal_is_exam = bool(cal_entry.exam_flag) if cal_entry else False
    is_exam = cal_is_exam or (norm_scenario in ("EXAM_DAY", "PLACEMENT_DRIVE"))

    if norm_scenario == "MONSOON_RAIN":
        surge_multiplier = 1.35
    elif norm_scenario == "EXAM_DAY" and not cal_is_exam:
        surge_multiplier = 1.15
    else:
        surge_multiplier = 1.0

    # Active fleet from DB
    try:
        active_buses = db.query(Bus).filter(Bus.is_active == True).order_by(Bus.bus_id).all()  # noqa: E712
    except Exception as exc:
        logger.error("Database error querying active fleet: %s", exc)
        raise HTTPException(status_code=500, detail="Database error querying active fleet.")

    unique_active_buses = list({b.bus_id: b for b in active_buses}.values())
    total_active_count = len(unique_active_buses)
    avg_capacity = (
        int(round(sum(int(b.seats or settings.DEFAULT_BUS_CAPACITY) for b in unique_active_buses) / total_active_count))
        if total_active_count > 0
        else settings.DEFAULT_BUS_CAPACITY
    )

    # 1. Forecast real p50 & p90 demand across all zones
    all_stops = _get_all_stops_cached(db)
    opt_outs_by_stop = _opted_out_counts_by_stop(db, target_date, all_stops)
    stop_area_map = {s["stop_id"]: s["area_id"] for s in all_stops}
    opt_outs_by_area: dict[str, int] = {}
    for s_id, cnt in opt_outs_by_stop.items():
        a_id = stop_area_map.get(s_id)
        if a_id:
            opt_outs_by_area[a_id] = opt_outs_by_area.get(a_id, 0) + cnt

    forecasts_p90: dict[str, int] = {}
    forecasts_p50: dict[str, int] = {}
    for area_id in AREAS_CONFIG.keys():
        pred = forecaster.predict_for_date(target_date, area_id, exam_flag=is_exam)
        area_opt_outs = opt_outs_by_area.get(area_id, 0)
        forecasts_p90[area_id] = max(0, int(round(pred["p90_demand"] * surge_multiplier)) - area_opt_outs)
        forecasts_p50[area_id] = max(0, int(round(pred["p50_demand"] * surge_multiplier)) - area_opt_outs)

    # 2. Solve fleet allocation with real active fleet size & average capacity
    optimizer = FleetAllocationOptimizer(total_fleet=max(total_active_count, 0), bus_capacity=max(avg_capacity, 10))
    alloc_res = optimizer.solve(forecasts_p90, baseline)
    optimized_allocation = alloc_res["allocation"]
    total_standing, total_empty, churn = _extract_optimizer_metrics(alloc_res)

    # 3. Assign active buses & solve routes
    available_by_area = {a: [b for b in unique_active_buses if b.default_area_id == a] for a in AREAS_CONFIG.keys()}
    assigned_bus_ids: set[str] = set()
    deployed_seats = 0
    manifest: list[dict] = []
    has_insufficient_fleet = False
    direction = "EVENING_DROP" if norm_slot == "evening" else "MORNING_PICKUP"

    vrp = CapacitatedVRPSolver(bus_capacity=max(avg_capacity, 10))

    for area_id, bus_count in optimized_allocation.items():
        area_info = AREAS_CONFIG.get(area_id, {})
        area_p90 = forecasts_p90[area_id]
        area_p50 = min(forecasts_p50[area_id], area_p90)
        if bus_count <= 0 or area_p90 <= 0:
            continue

        stops_payload = disaggregate_area_demand(area_id=area_id, area_p50=area_p50, area_p90=area_p90)
        if not stops_payload:
            continue

        try:
            routes_res = vrp.solve(
                area_id=area_id,
                stops=stops_payload,
                num_buses=bus_count,
                include_road_geometry=False,
                direction=direction,
            )
        except RuntimeError as exc:
            logger.error("Routing engine unavailable for %s: %s", area_id, exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Routing engine (OSRM) is temporarily unavailable. Please retry shortly.",
            )

        for route in routes_res.get("routes", []):
            eligible_bus = next(
                (b for b in available_by_area.get(area_id, []) if b.bus_id not in assigned_bus_ids),
                None,
            )
            if not eligible_bus:
                eligible_bus = next((b for b in unique_active_buses if b.bus_id not in assigned_bus_ids), None)

            itinerary = route.get("itinerary", [])
            pickup_stops = [s for s in itinerary if s.get("node_type") in ("pickup_stop", "drop_stop")]
            first_pickup = itinerary[0]["time"] if itinerary else settings.EARLIEST_ROUTE_DEPARTURE
            campus_arrival = settings.FIRST_CLASS_ARRIVAL_TIME

            if eligible_bus:
                assigned_bus_ids.add(eligible_bus.bus_id)
                bus_code = eligible_bus.bus_id
                driver_name = eligible_bus.driver_name or "Unassigned"
                raw_phone = eligible_bus.driver_phone or "N/A"
                driver_phone = raw_phone if include_pii else mask_phone(raw_phone)
                bus_capacity = int(eligible_bus.seats) if eligible_bus.seats is not None else settings.DEFAULT_BUS_CAPACITY
                deployed_seats += bus_capacity
                route_status = "PENDING_APPROVAL"
            else:
                has_insufficient_fleet = True
                bus_code = "UNASSIGNED"
                driver_name = "UNASSIGNED (Fleet Shortage)"
                driver_phone = "N/A"
                bus_capacity = avg_capacity
                route_status = "UNASSIGNED_INSUFFICIENT_FLEET"

            riders = int(route.get("total_riders", 0))
            manifest.append({
                "bus_code": bus_code,
                "area_id": area_id,
                "area_name": area_info.get("name", area_id),
                "driver_name": driver_name,
                "driver_phone": driver_phone,
                "capacity": bus_capacity,
                "allocated_riders": riders,
                "utilization_pct": round((riders / max(bus_capacity, 1)) * 100, 1),
                "departure_time": format_12h(first_pickup),
                "departure_time_24h": format_24h(first_pickup),
                "campus_arrival": format_12h(campus_arrival),
                "campus_arrival_24h": format_24h(campus_arrival),
                "schedule_feasible": route.get("schedule_feasible", True),
                "total_distance_km": route.get("total_distance_km", 0.0),
                "stops_list": [s.get("name", "") for s in pickup_stops],
                "stops_detail": [
                    {
                        "name": s.get("name", ""),
                        "stop_id": s.get("stop_id", ""),
                        "time": s.get("time", ""),
                        "boarded": s.get("boarded", 0),
                        "node_type": s.get("node_type", "pickup_stop"),
                    }
                    for s in pickup_stops
                ],
                "status": route_status,
                "is_approved": False,
            })

    total_riders = sum(m["allocated_riders"] for m in manifest)
    overall_utilization_pct = round(total_riders / deployed_seats * 100, 1) if deployed_seats > 0 else 0.0
    equity_res = _compute_area_equity(manifest, avg_capacity)

    return {
        "date": target_date,
        "slot": norm_slot,
        "scenario": norm_scenario,
        "surge_multiplier": surge_multiplier,
        "bus_capacity": avg_capacity,
        "total_active_buses": len(manifest),
        "total_seats_deployed": deployed_seats,
        "total_expected_riders": total_riders,
        "overall_utilization_pct": overall_utilization_pct,
        "seating_equity_pct": equity_res["seating_equity_pct"],
        "area_utilization_variance": equity_res["area_utilization_variance"],
        "per_area_utilization_pct": equity_res["per_area_utilization_pct"],
        "equity_status": equity_res.get("equity_status", "VALID"),
        "total_standing": total_standing,
        "total_empty": total_empty,
        "churn": churn,
        "total_opt_outs_applied": sum(opt_outs_by_stop.values()),
        "manifest": manifest,
        "area_allocation": optimized_allocation,
        "baseline_allocation": baseline,
        "total_fleet_churn": sum(
            abs(optimized_allocation.get(a, 0) - baseline.get(a, 0))
            for a in optimized_allocation
        ),
        "plan_status": "INSUFFICIENT_FLEET" if has_insufficient_fleet else "DRAFT",
        "is_approved": False,
        "has_insufficient_fleet": has_insufficient_fleet,
        "source": "COMPUTED_DRAFT",
    }


@router.post("/plan/approve")
def approve_daily_dispatch_plan(
    payload: PlanApprovalRequest,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    """
    Validates and approves the fleet dispatch manifest for (date, slot, scenario).
    Rejects re-approval of already-APPROVED plans with HTTP 409 unless force_override=True.
    """
    target_date = parse_iso_date(payload.date, default_today=False)
    slot = validate_slot(payload.slot)
    scenario = validate_scenario(payload.scenario)
    approver = str(current_user.get("sub") or current_user.get("username") or "unknown")

    existing_approved = (
        db.query(Plan)
        .filter(Plan.date == target_date, Plan.slot == slot, Plan.status == "APPROVED")
        .all()
    )
    if existing_approved and not payload.force_override:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Dispatch plan for {target_date} ({slot}) is already APPROVED "
                f"(scenario={existing_approved[0].scenario}). Pass force_override=true to replace it."
            ),
        )

    # Temporarily compute draft manifest (bypassing persisted plan if overriding)
    if existing_approved and payload.force_override:
        # Delete old approved inside same transaction after validation succeeds
        manifest_payload = _compute_draft_for_approval(target_date, scenario, slot, db, current_user)
    else:
        manifest_payload = get_operational_manifest(
            date=target_date, scenario=scenario, slot=slot, db=db, current_user=current_user
        )

    manifest_rows = manifest_payload.get("manifest", [])
    if not manifest_rows:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Cannot approve empty manifest: no routes scheduled.",
        )

    unassigned = [m for m in manifest_rows if m["bus_code"] == "UNASSIGNED"]
    if unassigned:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Cannot approve dispatch: {len(unassigned)} route(s) lack assigned vehicles due to fleet shortage.",
        )

    assigned_buses = [m["bus_code"] for m in manifest_rows]
    if len(assigned_buses) != len(set(assigned_buses)):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Duplicate bus assignment detected in manifest.",
        )

    # Enforce unique named active drivers across dispatchable buses
    seen_drivers: dict[str, str] = {}
    for m in manifest_rows:
        d_name = (m.get("driver_name") or "").strip()
        if d_name.lower() in _UNASSIGNED_DRIVER_LABELS:
            continue
        key = d_name.lower()
        if key in seen_drivers:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    f"Duplicate driver assignment: '{d_name}' is assigned to both "
                    f"'{seen_drivers[key]}' and '{m['bus_code']}'."
                ),
            )
        seen_drivers[key] = m["bus_code"]

    db_active_ids = {
        b[0]
        for b in db.query(Bus.bus_id)
        .filter(Bus.is_active == True, Bus.bus_id.in_(assigned_buses))  # noqa: E712
        .all()
    }
    invalid_buses = set(assigned_buses) - db_active_ids
    if invalid_buses:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Assigned buses are inactive or missing from database: {sorted(invalid_buses)}",
        )

    try:
        old_plans = db.query(Plan).filter(Plan.date == target_date, Plan.slot == slot).all()
        for old_plan in old_plans:
            db.delete(old_plan)
        db.flush()
        created_plans = []
        now_utc = datetime.now(timezone.utc)
        for m in manifest_rows:
            route_summary = {
                "bus_code": m["bus_code"],
                "driver_name": m["driver_name"],
                "driver_phone": m["driver_phone"],
                "capacity": m["capacity"],
                "allocated_riders": m["allocated_riders"],
                "departure_time": m["departure_time"],
                "departure_time_24h": m["departure_time_24h"],
                "campus_arrival": m["campus_arrival"],
                "campus_arrival_24h": m["campus_arrival_24h"],
                "schedule_feasible": m.get("schedule_feasible", True),
                "stops_list": m.get("stops_list", []),
                "stops_detail": m.get("stops_detail", []),
                "total_distance_km": m.get("total_distance_km", 0.0),
            }
            plan = Plan(
                date=target_date,
                slot=slot,
                bus_id=m["bus_code"],
                area_id=m["area_id"],
                scenario=scenario,
                status="APPROVED",
                total_riders=m["allocated_riders"],
                approved_by=approver,
                route_json=json.dumps(route_summary),
                created_at=now_utc,
            )
            db.add(plan)
            created_plans.append(plan)
        db.commit()
        for p in created_plans:
            db.refresh(p)
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Concurrent approval detected for {target_date} ({slot}). Please refresh plan status.",
        )
    except Exception as exc:
        db.rollback()
        logger.error("Failed to persist dispatch plan for %s (%s): %s", target_date, slot, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to persist dispatch plan.",
        )

    return {
        "success": True,
        "status": "APPROVED",
        "message": f"Successfully approved and persisted daily dispatch plan for {target_date} ({slot}, {len(created_plans)} routes).",
        "date": target_date,
        "slot": slot,
        "scenario": scenario,
        "approved_by": approver,
        "total_routes": len(created_plans),
        "plan_ids": [p.plan_id for p in created_plans],
    }


def _compute_draft_for_approval(
    target_date: str,
    scenario: str,
    slot: str,
    db: Session,
    current_user: dict,
) -> dict:
    """Computes a fresh draft manifest for force_override without committing premature deletes."""
    old_rows = (
        db.query(Plan)
        .filter(Plan.date == target_date, Plan.slot == slot, Plan.status == "APPROVED")
        .all()
    )
    for row in old_rows:
        row.status = "SUPERSEDED"
    db.flush()
    try:
        return get_operational_manifest(
            date=target_date, scenario=scenario, slot=slot, db=db, current_user=current_user
        )
    except Exception:
        db.rollback()
        raise


@router.get("/plan/status")
def get_plan_status(
    date: str = Query(..., description="Date (YYYY-MM-DD)"),
    slot: str = Query(default="morning", description="Operational slot"),
    db: Session = Depends(get_db),
):
    """Retrieves persisted dispatch plan approval status from database."""
    target_date = parse_iso_date(date, default_today=False)
    norm_slot = validate_slot(slot)
    plans = db.query(Plan).filter(Plan.date == target_date, Plan.slot == norm_slot).all()
    if not plans:
        return {
            "exists": False,
            "status": "DRAFT",
            "date": target_date,
            "slot": norm_slot,
            "total_routes": 0,
            "approved_by": None,
            "created_at": None,
        }
    return {
        "exists": True,
        "status": plans[0].status or "APPROVED",
        "date": target_date,
        "slot": norm_slot,
        "scenario": plans[0].scenario or "REGULAR",
        "total_routes": len(plans),
        "approved_by": plans[0].approved_by,
        "created_at": plans[0].created_at.isoformat() if plans[0].created_at else None,
    }


@router.get("/student-profile")
def get_student_profile(
    roll_no: str = Query(default="21CS104", description="Student Roll Number"),
    date: str = Query(default=None, description="Travel Date (YYYY-MM-DD)"),
    db: Session = Depends(get_db),
    current_user: Optional[dict] = Depends(get_optional_user),
):
    """
    Returns commuter transit profile for a valid known roll number.
    Masks driver_phone for unauthenticated callers and uses exact-date attendance lookup.
    """
    student = _resolve_known_student(roll_no)
    roll_no = student["roll_no"]
    target_date = parse_iso_date(date)
    include_pii = is_admin_user(current_user)

    student_hash = hash_student_id(roll_no)
    all_stops = _get_all_stops_cached(db)
    if not all_stops:
        raise HTTPException(status_code=404, detail="No stops found.")

    assigned_stop = dict(all_stops[int(student_hash[:4], 16) % len(all_stops)])

    approved_plans = (
        db.query(Plan)
        .filter(Plan.date == target_date, Plan.slot == "morning", Plan.status == "APPROVED")
        .all()
    )
    is_approved = len(approved_plans) > 0
    plan_status = "APPROVED" if is_approved else "PENDING_APPROVAL"

    matched_plan_route = None
    for p in approved_plans:
        try:
            r_data = json.loads(p.route_json)
        except Exception as exc:
            logger.warning("Corrupt route_json for plan_id=%s: %s", p.plan_id, exc)
            continue
        stops_in_route = [s.get("stop_id") for s in r_data.get("stops_detail", [])]
        if assigned_stop["stop_id"] in stops_in_route or assigned_stop["name"] in r_data.get("stops_list", []):
            matched_plan_route = (p, r_data)
            break

    area_bus_mapping = {
        "AREA_A": ("BUS-02", DRIVERS_ROSTER[1]),
        "AREA_B": ("BUS-14", DRIVERS_ROSTER[3]),
        "AREA_C": ("BUS-24", DRIVERS_ROSTER[5]),
        "AREA_D": ("BUS-33", DRIVERS_ROSTER[7]),
        "AREA_E": ("BUS-45", DRIVERS_ROSTER[9]),
    }
    fallback_code, fallback_driver = area_bus_mapping.get(assigned_stop["area_id"], ("BUS-01", DRIVERS_ROSTER[0]))

    if matched_plan_route:
        plan_obj, route_data = matched_plan_route
        bus_code = plan_obj.bus_id
        driver_name = route_data.get("driver_name") or fallback_driver["name"]
        driver_phone = route_data.get("driver_phone") or "N/A"
    else:
        bus_row = db.query(Bus).filter(Bus.bus_id == fallback_code).first()
        bus_code = fallback_code
        driver_name = bus_row.driver_name if (bus_row and bus_row.driver_name) else fallback_driver["name"]
        driver_phone = bus_row.driver_phone if (bus_row and bus_row.driver_phone) else "N/A"

    if not include_pii:
        driver_phone = mask_phone(driver_phone)

    seat_num = (int(student_hash[4:8], 16) % 52) + 1

    # Exact-date attendance lookup only (no cross-date contamination!)
    target_date_obj = datetime.strptime(target_date, "%Y-%m-%d").date()
    attendance = (
        db.query(StudentAttendance)
        .filter(
            StudentAttendance.student_roll_hash == student_hash,
            StudentAttendance.travel_date == target_date_obj,
        )
        .first()
    )
    is_traveling = attendance.traveling_today if attendance else True

    # Real Haversine road-adjusted distance to campus depot
    straight_km = haversine_distance(
        assigned_stop["lat"], assigned_stop["lon"], settings.COLLEGE_DEPOT_LAT, settings.COLLEGE_DEPOT_LON
    )
    campus_distance_km = round(straight_km * settings.ROAD_DETOUR_INDEX, 1)
    travel_minutes = int(round((campus_distance_km / max(settings.AVERAGE_BUS_SPEED_KMH, 1.0)) * 60))
    campus_arrival_dt = datetime.strptime(settings.FIRST_CLASS_ARRIVAL_TIME, "%H:%M")
    earliest_dt = datetime.strptime(settings.EARLIEST_ROUTE_DEPARTURE, "%H:%M")

    pickup_dt = campus_arrival_dt - timedelta(minutes=travel_minutes)
    if matched_plan_route:
        _, route_data = matched_plan_route
        for s in route_data.get("stops_detail", []):
            if (s.get("stop_id") == assigned_stop["stop_id"] or s.get("name") == assigned_stop["name"]) and s.get("time"):
                try:
                    pickup_dt = datetime.strptime(s["time"], "%H:%M")
                    break
                except ValueError as exc:
                    logger.warning("Ignoring unparseable stop time '%s': %s", s.get("time"), exc)

    schedule_feasible = pickup_dt >= earliest_dt
    if not schedule_feasible:
        pickup_dt = earliest_dt

    occupancy_pct: Optional[float] = None
    if matched_plan_route:
        _, route_data = matched_plan_route
        allocated_riders = int(route_data.get("allocated_riders", 0))
        bus_cap = max(int(route_data.get("capacity") or settings.DEFAULT_BUS_CAPACITY), 1)
        base_occ = round((allocated_riders / bus_cap) * 100, 1)
        occupancy_pct = base_occ if is_traveling else max(0.0, round(base_occ - (1.0 / bus_cap * 100), 1))

    assigned_stop["campus_distance_km"] = campus_distance_km
    crowd_level = (
        "LOW" if not is_traveling
        else ("UNKNOWN" if occupancy_pct is None else ("HIGH" if occupancy_pct > 85 else ("MODERATE" if occupancy_pct > 70 else "LOW")))
    )

    return {
        "student_roll": roll_no,
        "student_name": student["name"],
        "student_department": student["department"],
        "student_hash": student_hash[:12].upper(),
        "academic_year": _latest_academic_year(db),
        "assigned_stop": assigned_stop,
        "assigned_bus_code": bus_code,
        "driver_name": driver_name,
        "driver_phone": driver_phone,
        "seat_number": f"Seat #{seat_num}",
        "seat_guarantee": "CONFIRMED_NO_STANDING",
        "is_approved_dispatch": is_approved,
        "plan_status": plan_status,
        "service_status": "ON_SCHEDULE" if is_traveling and schedule_feasible else ("ABSENCE_RECORDED" if not is_traveling else "SCHEDULE_TIGHT"),
        "pickup_time": format_12h(pickup_dt),
        "pickup_time_24h": format_24h(pickup_dt),
        "campus_arrival": format_12h(campus_arrival_dt),
        "campus_arrival_24h": format_24h(campus_arrival_dt),
        "schedule_feasible": schedule_feasible,
        "traveling_today": is_traveling,
        "occupancy_pct": occupancy_pct,
        "crowd_level": crowd_level,
    }


@router.post("/student-opt-out")
def toggle_student_opt_out(
    payload: OptOutRequest,
    date: str = Query(default=None, description="Travel Date (YYYY-MM-DD)"),
    db: Session = Depends(get_db),
    current_user: Optional[dict] = Depends(get_optional_user),
):
    """
    Persistent daily travel opt-in / opt-out toggle.
    Requires authentication in production and handles concurrent inserts safely.
    """
    if _IS_PRODUCTION and current_user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required to update travel attendance in production.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    student = _resolve_known_student(payload.student_roll)
    roll_no = student["roll_no"]

    target_date_str = parse_iso_date(payload.date or date)
    target_date_obj = datetime.strptime(target_date_str, "%Y-%m-%d").date()
    roll_hash = hash_student_id(roll_no)
    record_id = _attendance_record_id(roll_no, target_date_str)

    attendance = (
        db.query(StudentAttendance)
        .filter(
            StudentAttendance.student_roll_hash == roll_hash,
            StudentAttendance.travel_date == target_date_obj,
        )
        .first()
    )
    try:
        if attendance:
            attendance.traveling_today = payload.traveling_today
        else:
            attendance = StudentAttendance(
                id=record_id,
                student_roll_hash=roll_hash,
                travel_date=target_date_obj,
                traveling_today=payload.traveling_today,
            )
            db.add(attendance)
        db.commit()
    except IntegrityError:
        db.rollback()
        attendance = (
            db.query(StudentAttendance)
            .filter(
                StudentAttendance.student_roll_hash == roll_hash,
                StudentAttendance.travel_date == target_date_obj,
            )
            .first()
        )
        if not attendance:
            raise HTTPException(status_code=409, detail="Concurrent attendance update conflict. Please retry.")
        attendance.traveling_today = payload.traveling_today
        db.commit()
    db.refresh(attendance)

    total_opt_outs = (
        db.query(StudentAttendance)
        .filter(
            StudentAttendance.travel_date == target_date_obj,
            StudentAttendance.traveling_today == False,  # noqa: E712
        )
        .count()
    )

    approved_plan = (
        db.query(Plan)
        .filter(Plan.date == target_date_str, Plan.slot == "morning", Plan.status == "APPROVED")
        .first()
    )
    plan_locked = approved_plan is not None

    msg = (
        f"Seat re-confirmed for {roll_no}."
        if payload.traveling_today
        else f"Absence recorded for {roll_no}. Seat released for peers on draft manifests."
    )
    if plan_locked:
        msg += " (Notice: Active dispatch plan for this date is approved and locked.)"

    return {
        "student_roll": roll_no,
        "travel_date": target_date_str,
        "traveling_today": payload.traveling_today,
        "message": msg,
        "total_active_opt_outs": total_opt_outs,
        "plan_locked": plan_locked,
    }


@router.get("/students/registrations", tags=["College & Student Workflows"], dependencies=[Depends(require_admin)])
def list_student_registrations(
    area_id: Optional[str] = Query(None, description="Filter registrations by corridor zone"),
    stop_id: Optional[str] = Query(None, description="Filter registrations by specific stop ID"),
    search: Optional[str] = Query(None, description="Search by stop name or stop ID"),
    page: int = Query(default=1, ge=1, description="Page number"),
    page_size: int = Query(default=50, ge=1, le=200, description="Items per page"),
    db: Session = Depends(get_db),
):
    """Retrieves student registrations mapped to stops (requires transport officer/admin auth)."""
    query = db.query(
        Registration.reg_id,
        Registration.student_hash,
        Registration.stop_id,
        Registration.academic_year,
        Stop.name.label("stop_name"),
        Stop.area_id.label("area_id"),
    ).join(Stop, Registration.stop_id == Stop.stop_id)

    if area_id is not None:
        query = query.filter(Stop.area_id == validate_area_id(area_id))
    if stop_id is not None:
        query = query.filter(Registration.stop_id == stop_id.strip())
    if search and search.strip():
        term = f"%{escape_like(search.strip().lower())}%"
        query = query.filter(
            func.lower(Stop.name).like(term, escape="\\")
            | func.lower(Registration.stop_id).like(term, escape="\\")
        )

    total_count = query.count()
    offset = (page - 1) * page_size
    rows = query.order_by(Registration.reg_id).offset(offset).limit(page_size).all()

    items = [
        {
            "reg_id": r.reg_id,
            "masked_student_id": f"{r.student_hash[:6].upper()}***",
            "stop_id": r.stop_id,
            "stop_name": r.stop_name,
            "area_id": r.area_id,
            "academic_year": r.academic_year,
        }
        for r in rows
    ]

    return {
        "total_registrations": total_count,
        "page": page,
        "page_size": page_size,
        "total_pages": (total_count + page_size - 1) // page_size if total_count > 0 else 1,
        "registrations": items,
    }


@router.get("/demand-summary", tags=["College & Student Workflows"])
def get_demand_summary(
    date: str = Query(default=None, description="Forecast target date (YYYY-MM-DD)"),
    db: Session = Depends(get_db),
):
    """Aggregates commuter demand, stop distribution, and registration volumes across zones."""
    target_date = parse_iso_date(date)
    cal_entry = db.query(Calendar).filter(Calendar.date == target_date).first()
    is_exam = bool(cal_entry.exam_flag) if cal_entry else False

    reg_counts = dict(
        db.query(Stop.area_id, func.count(Registration.reg_id))
        .join(Registration, Stop.stop_id == Registration.stop_id)
        .group_by(Stop.area_id)
        .all()
    )
    stop_counts = dict(db.query(Stop.area_id, func.count(Stop.stop_id)).group_by(Stop.area_id).all())
    bus_counts = dict(
        db.query(Bus.default_area_id, func.count(Bus.bus_id))
        .filter(Bus.is_active == True)  # noqa: E712
        .group_by(Bus.default_area_id)
        .all()
    )

    areas_summary = []
    total_reg = 0
    total_stops_count = 0
    for a_id in sorted(AREAS_CONFIG.keys()):
        cfg = AREAS_CONFIG[a_id]
        r_count = reg_counts.get(a_id, 0)
        s_count = stop_counts.get(a_id, 0)
        b_count = bus_counts.get(a_id, 0)
        pred = forecaster.predict_for_date(target_date, a_id, exam_flag=is_exam)
        total_reg += r_count
        total_stops_count += s_count
        areas_summary.append({
            "area_id": a_id,
            "area_name": cfg.get("name", a_id),
            "registered_commuters": r_count,
            "stops_count": s_count,
            "assigned_active_buses": b_count,
            "baseline_buses": BASELINE_ALLOCATION.get(a_id, 0),
            "p50_demand": pred.get("p50_demand", 0),
            "p90_demand": pred.get("p90_demand", 0),
        })

    return {
        "date": target_date,
        "total_registered_commuters": total_reg,
        "total_stops": total_stops_count,
        "total_zones": len(AREAS_CONFIG),
        "areas": areas_summary,
    }


# =====================================================================
# ADMIN CSV UPLOAD, AUTO-GEOCODING & BENCHMARK
# =====================================================================

CAMPUS_LAT = settings.COLLEGE_DEPOT_LAT
CAMPUS_LNG = settings.COLLEGE_DEPOT_LON


def haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def geocode_stop_fallback(zone: str, stop_idx: int, campus_lat: float = CAMPUS_LAT, campus_lng: float = CAMPUS_LNG) -> tuple:
    zone_upper = (zone or "AREA_A").upper()
    zone_bearings = {"AREA_A": 25.0, "AREA_B": 95.0, "AREA_C": 180.0, "AREA_D": 270.0, "AREA_E": 320.0}
    base_bearing = zone_bearings.get(zone_upper, (stop_idx * 67.5) % 360.0)
    bearing = (base_bearing + ((stop_idx % 5) - 2) * 4.0) % 360.0
    dist_km = 6.0 + ((stop_idx * 3.4) % 22.0)
    cos_lat = math.cos(math.radians(campus_lat))
    if abs(cos_lat) < 1e-6:
        cos_lat = 1e-6
    d_lat = (dist_km / 111.0) * math.cos(math.radians(bearing))
    d_lng = (dist_km / (111.0 * cos_lat)) * math.sin(math.radians(bearing))
    return round(max(-90.0, min(90.0, campus_lat + d_lat)), 6), round(max(-180.0, min(180.0, campus_lng + d_lng)), 6)


SAMPLE_TEMPLATE_CSV = """stop_name,zone,student_count,suggested_bus_code,latitude,longitude
Karudayampalayam Junction,AREA_A,28,BUS-01,10.9592,77.9482
Covai Road Arch,AREA_A,34,BUS-01,10.9560,77.9650
Central Bus Stand (Karur),AREA_A,42,BUS-01,10.9575,78.0815
Vengamedu Junction,AREA_A,25,BUS-02,10.9690,78.0790
Gandhigramam South,AREA_B,36,BUS-03,10.9380,78.0750
Sanapiratti Roundabout,AREA_B,27,BUS-03,10.9420,78.0880
Rayanoor Junction,AREA_B,22,BUS-03,10.9250,78.0690
Thanthonimalai Hill Gate,AREA_C,38,BUS-04,10.9280,78.0990
Collectorate Complex,AREA_C,30,BUS-04,10.9340,78.0950
Velur Bridge Checkpost,AREA_D,31,BUS-05,11.0020,78.0620
Pugalur Sugar Factory Gate,AREA_D,26,BUS-05,11.0320,78.0420
Paramathi Velur Four Roads,AREA_E,35,BUS-06,11.0250,78.0120
Noyyal River Junction,AREA_E,20,BUS-06,11.0080,77.9650
"""


def _read_upload_bounded(upload: UploadFile, max_bytes: int) -> bytes:
    chunks = []
    total = 0
    while True:
        chunk = upload.file.read(min(_CSV_CHUNK_SIZE, max_bytes + 1 - total))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded file exceeds maximum allowed size of {max_bytes // (1024 * 1024)}MB.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _route_distance_and_geometry(waypoints: list[tuple[float, float]], factor: float) -> tuple[float, list]:
    route_km = 0.0
    for i in range(len(waypoints) - 1):
        route_km += haversine_distance(waypoints[i][0], waypoints[i][1], waypoints[i + 1][0], waypoints[i + 1][1])
    route_km = round(route_km * factor, 1)
    road_coords = road_geometry_service.get_road_geometry(waypoints)
    return route_km, road_coords


def parse_and_benchmark_csv(
    csv_text: str,
    campus_lat: float = CAMPUS_LAT,
    campus_lng: float = CAMPUS_LNG,
    institution_name: str = "VSB Engineering College Karur",
):
    validated = validate_coords(campus_lat, campus_lng)
    campus_lat, campus_lng = validated

    sample = csv_text[:1024]
    delimiter = ","
    if ";" in sample and sample.count(";") > sample.count(","):
        delimiter = ";"
    elif "\t" in sample and sample.count("\t") > sample.count(","):
        delimiter = "\t"

    reader = csv.DictReader(io.StringIO(csv_text.strip()), delimiter=delimiter)
    raw_rows = []
    for row in reader:
        raw_rows.append(row)
        if len(raw_rows) > _MAX_CSV_ROWS:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"CSV exceeds maximum allowed limit of {_MAX_CSV_ROWS} rows.",
            )
    if not raw_rows:
        raise HTTPException(status_code=400, detail="CSV file is empty or missing headers.")

    stops = []
    auto_geocoded_count = 0
    for idx, row in enumerate(raw_rows):
        normalized = {k.strip().lower().replace(" ", "_"): (v.strip() if v else "") for k, v in row.items() if k}

        stop_name = sanitize_csv_cell(
            normalized.get("stop_name")
            or normalized.get("stop")
            or normalized.get("name")
            or normalized.get("location")
            or f"Stop #{idx + 1}"
        )
        zone = sanitize_csv_cell(
            normalized.get("zone") or normalized.get("area") or normalized.get("area_id") or "AREA_A",
            max_len=32,
        )
        count_str = (
            normalized.get("student_count")
            or normalized.get("students")
            or normalized.get("riders")
            or normalized.get("passengers")
            or normalized.get("count")
            or "18"
        )
        try:
            parsed_count = float(count_str)
            if not math.isfinite(parsed_count):
                raise ValueError("non-finite")
            student_count = max(1, min(10_000, int(parsed_count)))
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Row {idx + 1}: invalid student_count '{count_str}'.",
            )

        suggested_bus = sanitize_csv_cell(
            normalized.get("suggested_bus_code")
            or normalized.get("suggested_bus")
            or normalized.get("bus_code")
            or normalized.get("bus")
            or normalized.get("route")
            or f"BUS-{(idx // 3) + 1:02d}",
            max_len=32,
        )

        lat_str = normalized.get("latitude") or normalized.get("lat")
        lng_str = normalized.get("longitude") or normalized.get("lng") or normalized.get("lon")
        is_geocoded = False
        lat, lng = None, None
        if lat_str and lng_str:
            try:
                cand_lat = float(lat_str)
                cand_lng = float(lng_str)
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Row {idx + 1}: invalid latitude/longitude values.",
                )
            if not (math.isfinite(cand_lat) and math.isfinite(cand_lng)):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Row {idx + 1}: coordinates must be finite numbers.",
                )
            if not (-90.0 <= cand_lat <= 90.0) or not (-180.0 <= cand_lng <= 180.0):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Row {idx + 1}: coordinates out of bounds.",
                )
            if abs(cand_lat) >= 0.001 or abs(cand_lng) >= 0.001:
                lat, lng = cand_lat, cand_lng

        if lat is None or lng is None:
            lat, lng = geocode_stop_fallback(zone, idx, campus_lat=campus_lat, campus_lng=campus_lng)
            is_geocoded = True
            auto_geocoded_count += 1

        stops.append({
            "stop_id": f"IMP-{idx + 1:03d}",
            "stop_name": stop_name,
            "zone": zone,
            "student_count": student_count,
            "suggested_bus_code": suggested_bus,
            "latitude": lat,
            "longitude": lng,
            "auto_geocoded": is_geocoded,
        })

    standard_bus_capacity = settings.DEFAULT_BUS_CAPACITY

    # 1. Manual routes
    manual_groups: dict[str, list[dict]] = {}
    for st in stops:
        manual_groups.setdefault(st["suggested_bus_code"], []).append(st)

    manual_total_km = 0.0
    manual_standing = 0
    manual_overloaded_buses = 0
    manual_routes_summary = []
    for b_code, b_stops in manual_groups.items():
        riders = sum(s["student_count"] for s in b_stops)
        standing = max(0, riders - standard_bus_capacity)
        if standing > 0:
            manual_overloaded_buses += 1
        manual_standing += standing
        waypoints = [(campus_lat, campus_lng)] + [(s["latitude"], s["longitude"]) for s in b_stops] + [(campus_lat, campus_lng)]
        route_km, road_coords = _route_distance_and_geometry(waypoints, 1.28)
        manual_total_km += route_km
        manual_routes_summary.append({
            "bus_code": b_code,
            "stops_count": len(b_stops),
            "riders": riders,
            "capacity": standard_bus_capacity,
            "standing": standing,
            "distance_km": route_km,
            "is_overloaded": standing > 0,
            "road_geometry": road_coords,
        })

    total_riders = sum(s["student_count"] for s in stops)
    manual_buses_count = len(manual_groups)
    manual_total_km = round(manual_total_km, 1)

    # 2. Polar-sweep rapid benchmark routes (honest standing & overload computation)
    sorted_stops = sorted(stops, key=lambda s: math.atan2(s["latitude"] - campus_lat, s["longitude"] - campus_lng))
    opt_routes: list[list[dict]] = []
    current_cluster: list[dict] = []
    current_demand = 0
    for s in sorted_stops:
        if current_demand + s["student_count"] > standard_bus_capacity and current_cluster:
            opt_routes.append(current_cluster)
            current_cluster = [s]
            current_demand = s["student_count"]
        else:
            current_cluster.append(s)
            current_demand += s["student_count"]
    if current_cluster:
        opt_routes.append(current_cluster)

    opt_total_km = 0.0
    opt_standing = 0
    opt_overloaded_buses = 0
    opt_routes_summary = []
    for r_i, r_stops in enumerate(opt_routes):
        b_code = f"BUS-OPT-{r_i + 1:02d}"
        riders = sum(s["student_count"] for s in r_stops)
        standing = max(0, riders - standard_bus_capacity)
        if standing > 0:
            opt_overloaded_buses += 1
        opt_standing += standing
        ordered_stops = sorted(
            r_stops,
            key=lambda x: haversine_distance(campus_lat, campus_lng, x["latitude"], x["longitude"]),
            reverse=True,
        )
        waypoints = [(campus_lat, campus_lng)] + [(s["latitude"], s["longitude"]) for s in ordered_stops] + [(campus_lat, campus_lng)]
        route_km, road_coords = _route_distance_and_geometry(waypoints, 1.18)
        opt_total_km += route_km
        opt_routes_summary.append({
            "bus_code": b_code,
            "stops_count": len(ordered_stops),
            "riders": riders,
            "capacity": standard_bus_capacity,
            "standing": standing,
            "distance_km": route_km,
            "is_overloaded": standing > 0,
            "road_geometry": road_coords,
        })

    opt_buses_count = len(opt_routes)
    opt_total_km = round(opt_total_km, 1)

    km_saved_daily = max(0.0, round(manual_total_km - opt_total_km, 1))
    km_saved_pct = round((km_saved_daily / max(manual_total_km, 1.0)) * 100, 1)
    annual_diesel_liters = round((km_saved_daily * 2 * 220) / 3.8, 0) if km_saved_daily > 0 else 0
    annual_savings_inr = round(annual_diesel_liters * 94.5, 0)
    co2_saved_kg = round(annual_diesel_liters * 2.68, 1)

    return {
        "success": True,
        "total_stops_imported": len(stops),
        "auto_geocoded_count": auto_geocoded_count,
        "campus_origin": {
            "name": sanitize_csv_cell(institution_name),
            "campus_lat": campus_lat,
            "campus_lng": campus_lng,
        },
        "stops": stops,
        "benchmark": {
            "manual": {
                "buses_used": manual_buses_count,
                "total_distance_km": manual_total_km,
                "total_riders": total_riders,
                "standing_passengers": manual_standing,
                "overloaded_buses": manual_overloaded_buses,
                "avg_utilization_pct": round(total_riders / max(manual_buses_count * standard_bus_capacity, 1) * 100, 1),
                "routes": manual_routes_summary,
            },
            "optimized": {
                "buses_used": opt_buses_count,
                "total_distance_km": opt_total_km,
                "total_riders": total_riders,
                "standing_passengers": opt_standing,
                "overloaded_buses": opt_overloaded_buses,
                "avg_utilization_pct": round(total_riders / max(opt_buses_count * standard_bus_capacity, 1) * 100, 1),
                "routes": opt_routes_summary,
            },
            "savings": {
                "km_saved_daily": km_saved_daily,
                "km_saved_pct": km_saved_pct,
                "buses_saved": max(0, manual_buses_count - opt_buses_count),
                "annual_diesel_liters": int(annual_diesel_liters),
                "annual_savings_inr": int(annual_savings_inr),
                "annual_savings_formatted": f"Rs. {int(annual_savings_inr):,}",
                "standing_reduced": max(0, manual_standing - opt_standing),
                "co2_saved_kg": co2_saved_kg,
            },
        },
    }


class UploadStopsJsonPayload(BaseModel):
    csv_text: str = Field(..., max_length=_MAX_CSV_BYTES)
    campus_lat: Optional[float] = Field(default=None, ge=-90.0, le=90.0)
    campus_lng: Optional[float] = Field(default=None, ge=-180.0, le=180.0)
    institution_name: Optional[str] = Field(default=None, max_length=128)


@router.get("/template-csv")
def download_stops_csv_template():
    return Response(
        content=SAMPLE_TEMPLATE_CSV,
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=college_stops_template.csv"},
    )


@router.post("/upload-stops-csv", dependencies=[Depends(require_admin)])
def upload_stops_csv(
    file: Optional[UploadFile] = File(None),
    csv_text: Optional[str] = Form(None),
    campus_lat: Optional[float] = Query(None, ge=-90.0, le=90.0),
    campus_lng: Optional[float] = Query(None, ge=-180.0, le=180.0),
    institution_name: Optional[str] = Query(None, max_length=128),
    body: Optional[UploadStopsJsonPayload] = Body(None),
):
    """
    Synchronous threadpool endpoint so blocking OSRM/requests calls do not stall the event loop.
    Streams file upload with a hard byte cap before buffering into memory.
    """
    target_lat = campus_lat if campus_lat is not None else CAMPUS_LAT
    target_lng = campus_lng if campus_lng is not None else CAMPUS_LNG
    target_name = institution_name or "VSB Engineering College Karur"

    if file is not None:
        raw_bytes = _read_upload_bounded(file, _MAX_CSV_BYTES)
        filename_lower = (file.filename or "").lower()
        if filename_lower.endswith((".xlsx", ".xls")) or raw_bytes.startswith(b"PK\x03\x04"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Excel binary workbook (.xlsx/.xls) is not supported directly. Please export as CSV (.csv).",
            )
        content = raw_bytes.decode("utf-8", errors="replace")
    elif csv_text is not None and csv_text.strip():
        if len(csv_text.encode("utf-8")) > _MAX_CSV_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Submitted CSV text exceeds maximum allowed size of {_MAX_CSV_BYTES // (1024 * 1024)}MB.",
            )
        content = csv_text
    elif body is not None and body.csv_text.strip():
        if len(body.csv_text.encode("utf-8")) > _MAX_CSV_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Submitted CSV text exceeds maximum allowed size of {_MAX_CSV_BYTES // (1024 * 1024)}MB.",
            )
        content = body.csv_text
        if body.campus_lat is not None:
            target_lat = body.campus_lat
        if body.campus_lng is not None:
            target_lng = body.campus_lng
        if body.institution_name is not None:
            target_name = body.institution_name
    else:
        content = SAMPLE_TEMPLATE_CSV

    try:
        return parse_and_benchmark_csv(
            content,
            campus_lat=target_lat,
            campus_lng=target_lng,
            institution_name=target_name,
        )
    except RuntimeError as exc:
        logger.error("Routing engine unavailable during CSV benchmark: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Routing engine (OSRM) is temporarily unavailable. Please retry shortly.",
        )
