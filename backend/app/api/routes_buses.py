import logging
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, inspect, text
from sqlalchemy.orm import Session

from backend.app.database import get_db, engine
from backend.app.models.bus import Bus
from backend.app.models.plan import Plan
from backend.app.schemas import BusSchema, BusCreateRequest, BusUpdateRequest
from backend.app.auth.auth_service import require_admin, get_optional_user
from backend.app.api.validators import escape_like, is_admin_user, mask_phone, validate_area_id
from backend.app.api.routes_crowding import invalidate_crowding_cache

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Fleet Inventory"])

_UNASSIGNED_DRIVER_LABELS = frozenset({"", "unassigned", "assigned college driver"})


def _normalize_bus_id(bus_id: str) -> str:
    cleaned = (bus_id or "").strip().upper()
    if not cleaned:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Bus ID cannot be empty.",
        )
    return cleaned


def _check_driver_conflict(db: Session, driver_name: str, exclude_bus_id: str | None = None) -> None:
    cleaned = (driver_name or "").strip()
    if cleaned.lower() in _UNASSIGNED_DRIVER_LABELS:
        return
    q = db.query(Bus).filter(Bus.is_active == True, func.lower(Bus.driver_name) == cleaned.lower())  # noqa: E712
    if exclude_bus_id:
        q = q.filter(Bus.bus_id != exclude_bus_id)
    conflict = q.first()
    if conflict:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Conflicting driver assignment: Driver '{cleaned}' is already assigned to "
                f"active bus '{conflict.bus_id}'. A driver cannot be assigned to multiple simultaneous vehicles."
            ),
        )


def ensure_bus_columns():
    """Ensure optional fleet management columns exist across SQLite and PostgreSQL."""
    try:
        inspector = inspect(engine)
        if not inspector.has_table("buses"):
            return
        existing_cols = {col["name"] for col in inspector.get_columns("buses")}
        new_cols = [
            ("registration_no", "VARCHAR(32)"),
            ("driver_name", "VARCHAR(64)"),
            ("driver_phone", "VARCHAR(32)"),
            ("depot_location", "VARCHAR(128)"),
            ("route_name", "VARCHAR(128)"),
        ]
        with engine.begin() as conn:
            for col_name, col_type in new_cols:
                if col_name not in existing_cols:
                    conn.execute(text(f"ALTER TABLE buses ADD COLUMN {col_name} {col_type}"))
                    logger.info("Added missing column buses.%s", col_name)
    except Exception as exc:
        logger.warning("Bus column migration check failed: %s", exc)


_ensure_bus_columns = ensure_bus_columns


@router.get("/buses/drivers", tags=["Fleet & Driver Inventory"], dependencies=[Depends(require_admin)])
def list_drivers(
    is_active: Optional[bool] = Query(None, description="Filter drivers by active status"),
    area_id: Optional[str] = Query(None, description="Filter drivers by default corridor"),
    search: Optional[str] = Query(None, description="Search driver name or phone"),
    limit: Optional[int] = Query(None, ge=1, le=500, description="Optional max rows"),
    offset: int = Query(0, ge=0, description="Pagination offset"),
    db: Session = Depends(get_db),
):
    """Authoritative roster of college drivers (requires transport officer/admin auth)."""
    query = db.query(Bus)
    if is_active is not None:
        query = query.filter(Bus.is_active == is_active)
    if area_id is not None:
        query = query.filter(Bus.default_area_id == validate_area_id(area_id))
    if search and search.strip():
        pattern = f"%{escape_like(search.strip().lower())}%"
        query = query.filter(
            func.lower(Bus.driver_name).like(pattern, escape="\\")
            | func.lower(Bus.driver_phone).like(pattern, escape="\\")
            | func.lower(Bus.bus_id).like(pattern, escape="\\")
        )

    query = query.order_by(Bus.bus_id).offset(offset)
    if limit is not None:
        query = query.limit(limit)
    buses = query.all()

    driver_roster = [
        {
            "driver_name": b.driver_name or "Unassigned",
            "driver_phone": b.driver_phone or "N/A",
            "assigned_bus_id": b.bus_id,
            "default_area_id": b.default_area_id,
            "is_active": b.is_active,
            "status": "ACTIVE" if b.is_active else "INACTIVE",
        }
        for b in buses
    ]

    return {
        "total_drivers": len(driver_roster),
        "drivers": driver_roster,
    }


@router.get("/buses", response_model=list[BusSchema])
def list_fleet(
    area_id: Optional[str] = Query(None, description="Filter fleet by default area"),
    is_active: Optional[bool] = Query(None, description="Filter fleet by active status"),
    search: Optional[str] = Query(None, description="Search bus code, registration, or driver"),
    limit: Optional[int] = Query(None, ge=1, le=500, description="Optional max rows"),
    offset: int = Query(0, ge=0, description="Pagination offset"),
    db: Session = Depends(get_db),
    current_user: Optional[dict] = Depends(get_optional_user),
):
    """Retrieves transit buses in the college fleet; masks driver phone for unauthenticated callers."""
    query = db.query(Bus)
    if area_id is not None:
        query = query.filter(Bus.default_area_id == validate_area_id(area_id))
    if is_active is not None:
        query = query.filter(Bus.is_active == is_active)
    if search and search.strip():
        pat = f"%{escape_like(search.strip().lower())}%"
        query = query.filter(
            func.lower(Bus.bus_id).like(pat, escape="\\")
            | func.lower(Bus.registration_no).like(pat, escape="\\")
            | func.lower(Bus.driver_name).like(pat, escape="\\")
        )
    query = query.order_by(Bus.bus_id).offset(offset)
    if limit is not None:
        query = query.limit(limit)
    buses = query.all()

    include_pii = is_admin_user(current_user)
    results = []
    for b in buses:
        d = b.to_dict()
        if not include_pii:
            d["driver_phone"] = mask_phone(d.get("driver_phone"))
        results.append(d)
    return results


@router.post("/buses", response_model=BusSchema, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_admin)])
def add_bus(payload: BusCreateRequest, db: Session = Depends(get_db)):
    """Registers a new bus into the college fleet."""
    bus_id = _normalize_bus_id(payload.bus_id)

    if db.query(Bus).filter(Bus.bus_id == bus_id).first():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Bus with ID '{bus_id}' already exists.",
        )

    default_area_id = validate_area_id(payload.default_area_id)
    driver_name = (payload.driver_name or "").strip() or "Unassigned"
    is_bus_active = payload.is_active is not False

    if is_bus_active:
        _check_driver_conflict(db, driver_name)

    new_bus = Bus(
        bus_id=bus_id,
        seats=payload.seats,
        default_area_id=default_area_id,
        is_active=is_bus_active,
        registration_no=payload.registration_no or f"TN 47 B {bus_id.replace('BUS-', '')}024",
        driver_name=driver_name,
        driver_phone=payload.driver_phone or "N/A",
        depot_location=payload.depot_location or "VSB Campus Depot, Karudayampalayam",
        route_name=payload.route_name or f"{default_area_id or 'Zone A'} Kovai Road Radial",
    )
    db.add(new_bus)
    db.commit()
    db.refresh(new_bus)
    invalidate_crowding_cache()
    return new_bus.to_dict()


@router.put("/buses/{bus_id}", response_model=BusSchema, dependencies=[Depends(require_admin)])
def update_bus(bus_id: str, payload: BusUpdateRequest, db: Session = Depends(get_db)):
    """Updates specifications, capacity, driver, or route for an existing bus."""
    norm_bus_id = _normalize_bus_id(bus_id)
    bus = db.query(Bus).filter(Bus.bus_id == norm_bus_id).first()
    if not bus:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Bus '{norm_bus_id}' not found.",
        )

    # Protect approved dispatch plans from deactivation or seat shrinkage below load
    approved_plans = (
        db.query(Plan)
        .filter(Plan.bus_id == norm_bus_id, Plan.status == "APPROVED")
        .all()
    )
    if approved_plans:
        if payload.is_active is False:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Cannot deactivate bus '{norm_bus_id}' because it is assigned in "
                    f"{len(approved_plans)} approved dispatch plan(s)."
                ),
            )
        if payload.seats is not None:
            max_assigned_load = max((int(p.total_riders or 0) for p in approved_plans), default=0)
            if payload.seats < max_assigned_load:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Cannot reduce capacity of bus '{norm_bus_id}' to {payload.seats} seats: "
                        f"an approved dispatch plan assigns {max_assigned_load} riders."
                    ),
                )

    if payload.seats is not None:
        bus.seats = payload.seats
    if payload.default_area_id is not None:
        bus.default_area_id = validate_area_id(payload.default_area_id)

    target_active = payload.is_active if payload.is_active is not None else bus.is_active
    target_driver = (payload.driver_name if payload.driver_name is not None else bus.driver_name or "").strip()

    if target_active:
        _check_driver_conflict(db, target_driver, exclude_bus_id=norm_bus_id)

    if payload.is_active is not None:
        bus.is_active = payload.is_active
    if payload.registration_no is not None:
        bus.registration_no = payload.registration_no
    if payload.driver_name is not None:
        bus.driver_name = target_driver or "Unassigned"
    if payload.driver_phone is not None:
        bus.driver_phone = payload.driver_phone
    if payload.depot_location is not None:
        bus.depot_location = payload.depot_location
    if payload.route_name is not None:
        bus.route_name = payload.route_name

    db.commit()
    db.refresh(bus)
    invalidate_crowding_cache()
    return bus.to_dict()


@router.delete("/buses/{bus_id}", dependencies=[Depends(require_admin)])
def delete_bus(bus_id: str, db: Session = Depends(get_db)):
    """Removes a bus from the fleet unless referenced in existing dispatch plans."""
    norm_bus_id = _normalize_bus_id(bus_id)
    bus = db.query(Bus).filter(Bus.bus_id == norm_bus_id).first()
    if not bus:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Bus '{norm_bus_id}' not found.",
        )

    plan_count = db.query(Plan).filter(Plan.bus_id == norm_bus_id).count()
    if plan_count > 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot delete bus '{norm_bus_id}' because it is assigned in {plan_count} "
                f"dispatch plan(s). Deactivate the vehicle instead (set is_active=False) "
                f"to preserve historical dispatch integrity and audit trail."
            ),
        )

    db.delete(bus)
    db.commit()
    invalidate_crowding_cache()
    return {"success": True, "message": f"Bus '{norm_bus_id}' successfully removed from fleet."}
