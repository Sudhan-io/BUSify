import logging
import threading
from fastapi import APIRouter, Body, Depends, HTTPException, status

from backend.app.auth.auth_service import require_admin
from backend.app.core.simulation.simulator import simulator
from backend.app.schemas import SimulateRequest

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Transit Simulation"])

_simulation_lock = threading.Lock()


@router.post("/simulate", dependencies=[Depends(require_admin)])
def run_simulation(req: SimulateRequest = Body(default_factory=SimulateRequest)):
    """
    Executes backtesting simulation benchmark comparing status-quo fixed allocation
    against BUSify's demand-aware dynamic allocation. Requires officer/admin auth.
    """
    if not _simulation_lock.acquire(blocking=False):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="A transit simulation is already running. Please retry once it finishes.",
        )
    try:
        result = simulator.simulate_date_range(sample_days=req.sample_days)
    except RuntimeError as exc:
        logger.error("Simulation runtime failure: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Simulation engine dependencies are temporarily unavailable.",
        )
    finally:
        _simulation_lock.release()

    sim_status = str(result.get("status", "")).upper()
    if sim_status == "NO_DATA":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=result.get("message") or "No historical data available for simulation.",
        )
    if sim_status == "ERROR":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=result.get("message") or "Simulation failed due to invalid parameters.",
        )
    return result
