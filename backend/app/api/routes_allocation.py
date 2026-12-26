from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from backend.app.api.validators import parse_iso_date
from backend.app.config import settings
from backend.app.core.allocation.optimizer import FleetAllocationOptimizer
from backend.app.core.data.synthetic_generator import AREAS_CONFIG
from backend.app.core.forecasting.lightgbm_model import forecaster
from backend.app.core.simulation.simulator import BASELINE_ALLOCATION
from backend.app.database import get_db
from backend.app.models.bus import Bus
from backend.app.models.calendar import Calendar
from backend.app.schemas import AllocationResponse

router = APIRouter(tags=["Fleet Allocation"])


def _active_fleet_params(db: Session) -> tuple[int, int]:
    active_buses = db.query(Bus.seats).filter(Bus.is_active == True).all()  # noqa: E712
    total_active = len(active_buses)
    if total_active == 0:
        return 0, settings.DEFAULT_BUS_CAPACITY
    avg_cap = int(round(sum(int(s[0] or settings.DEFAULT_BUS_CAPACITY) for s in active_buses) / total_active))
    return total_active, max(avg_cap, 10)


@router.get("/allocation", response_model=AllocationResponse)
def get_fleet_allocation(
    date: str = Query(default=None, description="Target optimization date (YYYY-MM-DD)"),
    db: Session = Depends(get_db),
):
    """
    Computes optimal fleet distribution across areas using OR-Tools CP-SAT
    against predicted p90 demand using the real active DB fleet.
    """
    target_date = parse_iso_date(date)
    cal_entry = db.query(Calendar).filter(Calendar.date == target_date).first()
    is_exam = bool(cal_entry.exam_flag) if cal_entry else False

    predicted_demands = {
        a_id: forecaster.predict_for_date(target_date, a_id, exam_flag=is_exam)["p90_demand"]
        for a_id in AREAS_CONFIG.keys()
    }

    total_active, avg_cap = _active_fleet_params(db)
    optimizer = FleetAllocationOptimizer(total_fleet=max(total_active, 0), bus_capacity=avg_cap)
    result = optimizer.solve(
        predicted_demands=predicted_demands,
        current_allocations=BASELINE_ALLOCATION,
    )

    metrics = result.get("metrics") or {
        "total_predicted_standing_students": result.get("total_standing", 0),
        "total_empty_seats": result.get("total_empty", 0),
        "total_fleet_churn_adjustments": result.get("total_churn", 0),
    }

    return AllocationResponse(
        date=target_date,
        status=result["status"],
        total_fleet_available=result["total_fleet_available"],
        total_buses_allocated=result["total_buses_allocated"],
        baseline_allocation=BASELINE_ALLOCATION,
        optimized_allocation=result["allocation"],
        metrics=metrics,
        per_area_details=result.get("per_area_details") or {},
    )
