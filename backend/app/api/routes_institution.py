import logging
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.app.api.validators import escape_like
from backend.app.auth.auth_service import require_super_admin
from backend.app.database import get_db
from backend.app.models.institution import Institution

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/institutions", tags=["Multi-Institution & Campus Scalability"])


class CorridorDefinition(BaseModel):
    id: str = Field(..., min_length=1, max_length=32)
    name: str = Field(..., min_length=1, max_length=128)
    bearing_deg: float = Field(..., ge=0.0, lt=360.0)


class InstitutionCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=128, description="College or University Name")
    campus_code: Optional[str] = Field(None, min_length=1, max_length=32, description="Short code e.g. VSBEC")
    city: str = Field(..., min_length=2, max_length=64, description="Campus City or Town")
    district: str = Field(default="Karur", max_length=64, description="Administrative District")
    state: str = Field(default="Tamil Nadu", max_length=64, description="State")
    campus_lat: float = Field(..., ge=-90.0, le=90.0, description="Campus Gate / Fleet Depot Latitude")
    campus_lng: float = Field(..., ge=-180.0, le=180.0, description="Campus Gate / Fleet Depot Longitude")
    depot_address: Optional[str] = Field(None, max_length=256, description="Physical street or campus address")
    total_fleet_size: int = Field(default=45, ge=1, le=500, description="Number of buses in college fleet")
    default_capacity: int = Field(default=55, ge=10, le=100, description="Seats per bus")


class SetActiveInstitutionRequest(BaseModel):
    institution_id: str = Field(..., min_length=1, max_length=64)


@router.get("/districts")
def list_districts(db: Session = Depends(get_db)):
    """Returns the list of unique districts represented in the database."""
    district_rows = db.query(Institution.district).filter(Institution.district.isnot(None)).distinct().all()
    districts = sorted({row[0] for row in district_rows if row[0]})
    return {
        "districts": ["All Districts"] + districts,
        "total_districts": len(districts),
    }


@router.get("")
def list_institutions(
    district: Optional[str] = Query(default=None, description="Filter by administrative district"),
    search: Optional[str] = Query(default=None, description="Search by college name, code, or city"),
    limit: Optional[int] = Query(default=None, ge=1, le=500, description="Optional max rows"),
    offset: int = Query(default=0, ge=0, description="Pagination offset"),
    db: Session = Depends(get_db),
):
    """Returns registered college transit networks from database."""
    query = db.query(Institution)

    if district and district != "All Districts":
        query = query.filter(func.lower(Institution.district) == district.strip().lower())

    if search and search.strip():
        q = f"%{escape_like(search.strip().lower())}%"
        query = query.filter(
            func.lower(Institution.name).like(q, escape="\\")
            | func.lower(Institution.campus_code).like(q, escape="\\")
            | func.lower(Institution.city).like(q, escape="\\")
            | func.lower(Institution.district).like(q, escape="\\")
        )

    query = query.order_by(Institution.id).offset(offset)
    if limit is not None:
        query = query.limit(limit)
    records = query.all()
    institutions = [inst.to_dict() for inst in records]
    return {
        "total_institutions": len(institutions),
        "institutions": institutions,
    }


@router.get("/active")
def get_active_institution(db: Session = Depends(get_db)):
    """Returns the currently active college campus profile from database."""
    active = db.query(Institution).filter(Institution.is_active == True).first()  # noqa: E712
    if not active:
        active = db.query(Institution).order_by(Institution.id).first()
    if not active:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No institutions registered in database.",
        )
    return active.to_dict()


@router.post("/active", dependencies=[Depends(require_super_admin)])
def set_active_institution(payload: SetActiveInstitutionRequest, db: Session = Depends(get_db)):
    """Switches the active college across the platform (System Administrator only)."""
    target_id = payload.institution_id.strip()
    target = db.query(Institution).filter(Institution.id == target_id).first()
    if not target:
        raise HTTPException(status_code=404, detail=f"Institution '{target_id}' not found.")

    try:
        db.query(Institution).update({Institution.is_active: False}, synchronize_session=False)
        target.is_active = True
        db.commit()
        db.refresh(target)
    except Exception as exc:
        db.rollback()
        logger.error("Failed to switch active institution to %s: %s", target_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update active institution.",
        )

    return {
        "success": True,
        "message": f"Activated campus: {target.name} ({target.city})",
        "active_institution": target.to_dict(),
    }


@router.post("", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_super_admin)])
def create_institution(payload: InstitutionCreateRequest, db: Session = Depends(get_db)):
    """Registers a new college or university campus (System Administrator only)."""
    slug_base = "".join(c for c in payload.name if c.isalnum()).upper()[:12] or "CAMPUS"
    new_id = f"INST_{slug_base}_{uuid.uuid4().hex[:8].upper()}"
    campus_code = (payload.campus_code or f"{slug_base[:4]}{uuid.uuid4().hex[:4].upper()}").strip().upper()
    city = payload.city.strip()

    corridors = [
        {"id": "AREA_A", "name": f"{city} West Corridor", "bearing_deg": 270.0},
        {"id": "AREA_B", "name": f"{city} South Hub", "bearing_deg": 180.0},
        {"id": "AREA_C", "name": f"{city} South-East", "bearing_deg": 135.0},
        {"id": "AREA_D", "name": f"{city} North Corridor", "bearing_deg": 0.0},
        {"id": "AREA_E", "name": f"{city} North-West", "bearing_deg": 315.0},
    ]

    try:
        db.query(Institution).update({Institution.is_active: False}, synchronize_session=False)
        new_inst = Institution(
            id=new_id,
            name=payload.name.strip(),
            campus_code=campus_code,
            city=city,
            district=(payload.district or city).strip(),
            state=payload.state.strip(),
            campus_lat=payload.campus_lat,
            campus_lng=payload.campus_lng,
            depot_address=(payload.depot_address or f"{payload.name.strip()} Main Gate Depot, {city}").strip(),
            total_fleet_size=payload.total_fleet_size,
            default_capacity=payload.default_capacity,
            is_active=True,
            corridors=corridors,
        )
        db.add(new_inst)
        db.commit()
        db.refresh(new_inst)
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"An institution with campus_code '{campus_code}' already exists.",
        )
    except Exception as exc:
        db.rollback()
        logger.error("Database error registering institution '%s': %s", payload.name, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to register institution.",
        )

    return {
        "success": True,
        "message": f"Successfully registered and activated campus: {new_inst.name}",
        "institution": new_inst.to_dict(),
    }
