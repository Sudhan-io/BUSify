from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.app.database import get_db
from backend.app.models.stop import Stop
from backend.app.models.registration import Registration
from backend.app.models.demand import DemandObservation
from backend.app.schemas import StopSchema, StopCreateRequest, StopUpdateRequest
from backend.app.auth.auth_service import require_admin
from backend.app.api.validators import validate_area_id

router = APIRouter(tags=["Transit Stops"])


def _invalidate_workflow_stops_cache() -> None:
    from backend.app.api.routes_workflow import invalidate_stops_cache
    invalidate_stops_cache()


@router.get("/stops", response_model=list[StopSchema])
def list_all_stops(
    area_id: Optional[str] = Query(None, description="Filter stops by transit corridor area"),
    limit: Optional[int] = Query(None, ge=1, le=500, description="Optional max rows"),
    offset: int = Query(0, ge=0, description="Pagination offset"),
    db: Session = Depends(get_db),
):
    """Retrieves designated campus bus stops with geocoordinates and registration counts."""
    query = db.query(Stop)
    if area_id is not None:
        query = query.filter(Stop.area_id == validate_area_id(area_id))
    query = query.order_by(Stop.area_id, Stop.sequence_order).offset(offset)
    if limit is not None:
        query = query.limit(limit)
    stops = query.all()

    counts_by_stop = dict(
        db.query(Registration.stop_id, func.count(Registration.reg_id))
        .group_by(Registration.stop_id)
        .all()
    )
    result = []
    for s in stops:
        d = s.to_dict()
        d["student_count"] = counts_by_stop.get(s.stop_id, 0)
        result.append(d)
    return result


@router.post("/stops", response_model=StopSchema, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_admin)])
def add_stop(payload: StopCreateRequest, db: Session = Depends(get_db)):
    """Registers a new transit stop along a corridor."""
    stop_id = payload.stop_id.strip()
    if db.query(Stop).filter(Stop.stop_id == stop_id).first():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Stop with ID '{stop_id}' already exists.",
        )
    area_id = validate_area_id(payload.area_id)

    new_stop = Stop(
        stop_id=stop_id,
        name=payload.name.strip(),
        lat=payload.lat,
        lon=payload.lon,
        area_id=area_id,
        sequence_order=payload.sequence_order,
    )
    db.add(new_stop)
    db.commit()
    db.refresh(new_stop)
    _invalidate_workflow_stops_cache()
    return new_stop.to_dict()


@router.put("/stops/{stop_id}", response_model=StopSchema, dependencies=[Depends(require_admin)])
def update_stop(stop_id: str, payload: StopUpdateRequest, db: Session = Depends(get_db)):
    """Updates coordinates, corridor zone, or sequence order for a stop."""
    norm_id = stop_id.strip()
    stop = db.query(Stop).filter(Stop.stop_id == norm_id).first()
    if not stop:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Stop with ID '{norm_id}' not found.",
        )

    if payload.area_id is not None:
        stop.area_id = validate_area_id(payload.area_id)
    if payload.name is not None:
        stop.name = payload.name.strip()
    if payload.lat is not None:
        stop.lat = payload.lat
    if payload.lon is not None:
        stop.lon = payload.lon
    if payload.sequence_order is not None:
        stop.sequence_order = payload.sequence_order

    db.commit()
    db.refresh(stop)
    _invalidate_workflow_stops_cache()
    return stop.to_dict()


@router.delete("/stops/{stop_id}", status_code=status.HTTP_200_OK, dependencies=[Depends(require_admin)])
def delete_stop(stop_id: str, db: Session = Depends(get_db)):
    """Decommissions a transit stop unless referenced by registrations or demand history."""
    norm_id = stop_id.strip()
    stop = db.query(Stop).filter(Stop.stop_id == norm_id).first()
    if not stop:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Stop with ID '{norm_id}' not found.",
        )

    reg_count = db.query(Registration).filter(Registration.stop_id == norm_id).count()
    obs_count = db.query(DemandObservation).filter(DemandObservation.stop_id == norm_id).count()
    if reg_count > 0 or obs_count > 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot delete stop '{norm_id}': referenced by {reg_count} student registration(s) "
                f"and {obs_count} historical demand observation(s)."
            ),
        )

    db.delete(stop)
    db.commit()
    _invalidate_workflow_stops_cache()
    return {"message": f"Stop '{norm_id}' removed successfully.", "stop_id": norm_id}
