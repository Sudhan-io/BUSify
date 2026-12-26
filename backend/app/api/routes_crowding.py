import threading
import time
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from backend.app.database import get_db
from backend.app.models.bus import Bus
from backend.app.models.calendar import Calendar
from backend.app.core.forecasting.lightgbm_model import forecaster
from backend.app.core.allocation.optimizer import FleetAllocationOptimizer
from backend.app.core.simulation.simulator import BASELINE_ALLOCATION
from backend.app.core.data.synthetic_generator import AREAS_CONFIG
from backend.app.api.validators import parse_iso_date, validate_area_id

router = APIRouter(tags=["Student Crowding"])

_CACHE_TTL_SECONDS = 60.0
_CACHE_MAX_ENTRIES = 64
_crowding_cache_lock = threading.Lock()
_crowding_cache: dict[tuple[str, bool, int, int], tuple[float, dict]] = {}


def invalidate_crowding_cache() -> None:
    """Clears cached area allocations after fleet or calendar changes."""
    with _crowding_cache_lock:
        _crowding_cache.clear()


def _get_area_allocation_cached(
    target_date: str,
    is_exam: bool,
    total_fleet: int,
    avg_capacity: int,
) -> dict:
    """Thread-safe bounded TTL cache for daily fleet allocation across areas."""
    key = (target_date, is_exam, total_fleet, avg_capacity)
    now = time.monotonic()
    with _crowding_cache_lock:
        entry = _crowding_cache.get(key)
        if entry is not None and (now - entry[0]) < _CACHE_TTL_SECONDS:
            return dict(entry[1])

    all_demands = {
        a: forecaster.predict_for_date(target_date, a, exam_flag=is_exam)["p90_demand"]
        for a in AREAS_CONFIG.keys()
    }
    optimizer = FleetAllocationOptimizer(total_fleet=max(total_fleet, 1), bus_capacity=max(avg_capacity, 10))
    alloc_res = optimizer.solve(all_demands, BASELINE_ALLOCATION)
    allocation = dict(alloc_res.get("allocation", {}))

    with _crowding_cache_lock:
        if len(_crowding_cache) >= _CACHE_MAX_ENTRIES:
            expired_keys = [k for k, (ts, _) in _crowding_cache.items() if (now - ts) >= _CACHE_TTL_SECONDS]
            for k in expired_keys:
                _crowding_cache.pop(k, None)
            if len(_crowding_cache) >= _CACHE_MAX_ENTRIES:
                _crowding_cache.pop(next(iter(_crowding_cache)), None)
        _crowding_cache[key] = (now, allocation)
    return dict(allocation)


@router.get("/crowding")
def get_bus_crowding(
    bus_id: str = Query(..., description="Target vehicle ID (e.g. BUS-01, BUS-14)"),
    date: str = Query(default=None, description="Date for crowd estimate (YYYY-MM-DD)"),
    db: Session = Depends(get_db),
):
    """
    Returns predicted crowd congestion indicators for a specific bus using real active fleet data.
    """
    norm_bus_id = bus_id.strip().upper()
    bus = db.query(Bus).filter(Bus.bus_id == norm_bus_id).first()
    if not bus:
        raise HTTPException(status_code=404, detail=f"Bus '{norm_bus_id}' not found in fleet.")

    target_date = parse_iso_date(date)
    assigned_area = validate_area_id(bus.default_area_id or "AREA_A")

    if not bus.is_active:
        return {
            "bus_id": bus.bus_id,
            "date": target_date,
            "seats_capacity": bus.seats,
            "assigned_area_id": assigned_area,
            "area_name": AREAS_CONFIG.get(assigned_area, {}).get("name", assigned_area),
            "crowd_level": "INACTIVE",
            "crowd_badge_color": "slate",
            "utilization_pct": 0.0,
            "expected_riders_p50": 0,
            "expected_riders_p90": 0,
            "advisory_message": "This bus is currently inactive or in maintenance and is not scheduled to operate.",
        }

    cal_entry = db.query(Calendar).filter(Calendar.date == target_date).first()
    is_exam = bool(cal_entry.exam_flag) if cal_entry else False

    active_buses = db.query(Bus).filter(Bus.is_active == True).all()  # noqa: E712
    total_active = len(active_buses)
    avg_capacity = (
        int(round(sum(int(b.seats) for b in active_buses if b.seats) / total_active))
        if total_active > 0
        else 55
    )

    pred = forecaster.predict_for_date(target_date, assigned_area, exam_flag=is_exam)
    p50_area = pred["p50_demand"]
    p90_area = pred["p90_demand"]

    allocation = _get_area_allocation_cached(target_date, is_exam, total_active, avg_capacity)
    buses_in_area = int(allocation.get(assigned_area, 0))

    if buses_in_area <= 0:
        return {
            "bus_id": bus.bus_id,
            "date": target_date,
            "seats_capacity": bus.seats,
            "assigned_area_id": assigned_area,
            "area_name": AREAS_CONFIG.get(assigned_area, {}).get("name", assigned_area),
            "crowd_level": "NO_SERVICE",
            "crowd_badge_color": "rose",
            "utilization_pct": 0.0,
            "expected_riders_p50": int(round(p50_area)),
            "expected_riders_p90": int(round(p90_area)),
            "advisory_message": "No active buses are currently allocated to this zone for the selected date.",
        }

    avg_passengers_p50 = round(p50_area / buses_in_area, 1)
    avg_passengers_p90 = round(p90_area / buses_in_area, 1)
    utilization_pct = round((avg_passengers_p90 / max(bus.seats, 1)) * 100, 1)

    if utilization_pct <= 70.0:
        crowd_level = "LOW"
        crowd_color = "emerald"
        message = "Ample seats available. Comfortable travel expected."
    elif utilization_pct <= 90.0:
        crowd_level = "MODERATE"
        crowd_color = "amber"
        message = "Normal ridership. Most seats will be occupied."
    elif utilization_pct <= 100.0:
        crowd_level = "BUSY"
        crowd_color = "orange"
        message = "High volume. Arrive early at your designated stop."
    else:
        crowd_level = "OVERCROWDED"
        crowd_color = "rose"
        message = "Standing passengers expected due to morning demand peak."

    return {
        "bus_id": bus.bus_id,
        "date": target_date,
        "seats_capacity": bus.seats,
        "assigned_area_id": assigned_area,
        "area_name": AREAS_CONFIG.get(assigned_area, {}).get("name", assigned_area),
        "crowd_level": crowd_level,
        "crowd_badge_color": crowd_color,
        "utilization_pct": utilization_pct,
        "expected_riders_p50": int(round(avg_passengers_p50)),
        "expected_riders_p90": int(round(avg_passengers_p90)),
        "advisory_message": message,
    }
