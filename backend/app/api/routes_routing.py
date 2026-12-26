import logging
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from backend.app.api.validators import (
    parse_iso_date,
    validate_area_id,
    validate_coords,
    validate_direction,
)
from backend.app.config import settings
from backend.app.core.allocation.optimizer import FleetAllocationOptimizer
from backend.app.core.data.synthetic_generator import AREAS_CONFIG
from backend.app.core.forecasting.disaggregator import disaggregate_area_demand
from backend.app.core.forecasting.lightgbm_model import forecaster
from backend.app.core.routing.vrp_solver import CapacitatedVRPSolver
from backend.app.core.simulation.simulator import BASELINE_ALLOCATION
from backend.app.database import get_db
from backend.app.models.bus import Bus
from backend.app.models.calendar import Calendar

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Vehicle Routing"])


@router.get("/routes")
def get_area_routes(
    area_id: str = Query(..., description="Target transit zone (e.g. AREA_A, AREA_B)"),
    date: str = Query(default=None, description="Date for route plan (YYYY-MM-DD)"),
    campus_lat: float = Query(default=None, description="Campus hub depot latitude"),
    campus_lng: float = Query(default=None, description="Campus hub depot longitude"),
    direction: str = Query(default="MORNING_PICKUP", description="MORNING_PICKUP or EVENING_DROP"),
    db: Session = Depends(get_db),
):
    """
    Computes capacitated vehicle routes and scheduled stop itineraries
    for the allocated active buses in the selected area.
    """
    norm_area_id = validate_area_id(area_id)
    target_date = parse_iso_date(date)
    norm_direction = validate_direction(direction)
    college_depot = validate_coords(campus_lat, campus_lng)

    cal_entry = db.query(Calendar).filter(Calendar.date == target_date).first()
    is_exam = bool(cal_entry.exam_flag) if cal_entry else False

    active_buses = db.query(Bus.seats).filter(Bus.is_active == True).all()  # noqa: E712
    total_active = len(active_buses)
    avg_cap = (
        int(round(sum(int(s[0] or settings.DEFAULT_BUS_CAPACITY) for s in active_buses) / total_active))
        if total_active > 0
        else settings.DEFAULT_BUS_CAPACITY
    )
    avg_cap = max(avg_cap, 10)

    area_forecast = forecaster.predict_for_date(target_date, norm_area_id, exam_flag=is_exam)
    if area_forecast["p90_demand"] <= 0:
        return {
            "status": "NO_DEMAND",
            "area_id": norm_area_id,
            "date": target_date,
            "direction": norm_direction,
            "is_holiday": bool(area_forecast.get("is_holiday", False)),
            "routes": [],
            "message": f"No commuter demand forecast for {norm_area_id} on {target_date}.",
        }

    all_demands = {
        a: forecaster.predict_for_date(target_date, a, exam_flag=is_exam)["p90_demand"]
        for a in AREAS_CONFIG.keys()
    }
    optimizer = FleetAllocationOptimizer(total_fleet=max(total_active, 0), bus_capacity=avg_cap)
    alloc_res = optimizer.solve(all_demands, BASELINE_ALLOCATION)
    buses_for_area = int(alloc_res["allocation"].get(norm_area_id, 0))

    if buses_for_area <= 0:
        return {
            "status": "NO_BUSES_ALLOCATED",
            "area_id": norm_area_id,
            "date": target_date,
            "direction": norm_direction,
            "routes": [],
            "message": f"No active buses allocated to {norm_area_id} on {target_date}.",
        }

    stops = disaggregate_area_demand(
        area_id=norm_area_id,
        area_p50=area_forecast["p50_demand"],
        area_p90=area_forecast["p90_demand"],
    )

    vrp = CapacitatedVRPSolver(bus_capacity=avg_cap)
    try:
        return vrp.solve(
            area_id=norm_area_id,
            stops=stops,
            num_buses=buses_for_area,
            college_depot=college_depot,
            direction=norm_direction,
        )
    except RuntimeError as exc:
        logger.error("Routing engine unavailable for %s: %s", norm_area_id, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Routing engine (OSRM) is temporarily unavailable. Please retry shortly.",
        )
