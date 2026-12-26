import math
from pydantic import BaseModel, Field, field_validator
from typing import Optional, List, Dict, Any


def _require_non_empty_str(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        raise ValueError("Value must not be empty or whitespace only.")
    return stripped


def _require_finite_coord(value: float | None, low: float, high: float) -> float | None:
    if value is None:
        return None
    if not math.isfinite(value):
        raise ValueError("Coordinate must be a finite number.")
    if value < low or value > high:
        raise ValueError(f"Coordinate must be between {low} and {high}.")
    return value


class StopSchema(BaseModel):
    stop_id: str
    name: str
    lat: float
    lon: float
    area_id: str
    sequence_order: int
    student_count: Optional[int] = 0


class StopCreateRequest(BaseModel):
    stop_id: str = Field(..., min_length=1, max_length=32)
    name: str = Field(..., min_length=1, max_length=128)
    lat: float = Field(..., ge=-90.0, le=90.0)
    lon: float = Field(..., ge=-180.0, le=180.0)
    area_id: str = Field(..., min_length=1, max_length=32)
    sequence_order: int = Field(default=1, ge=0, le=10000)

    @field_validator("stop_id", "name", "area_id")
    @classmethod
    def _strip_required(cls, v: str) -> str:
        return _require_non_empty_str(v)

    @field_validator("lat")
    @classmethod
    def _check_lat(cls, v: float) -> float:
        return _require_finite_coord(v, -90.0, 90.0)

    @field_validator("lon")
    @classmethod
    def _check_lon(cls, v: float) -> float:
        return _require_finite_coord(v, -180.0, 180.0)


class StopUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    lat: Optional[float] = Field(default=None, ge=-90.0, le=90.0)
    lon: Optional[float] = Field(default=None, ge=-180.0, le=180.0)
    area_id: Optional[str] = Field(default=None, min_length=1, max_length=32)
    sequence_order: Optional[int] = Field(default=None, ge=0, le=10000)

    @field_validator("name", "area_id")
    @classmethod
    def _strip_optional(cls, v: str | None) -> str | None:
        return _require_non_empty_str(v)

    @field_validator("lat")
    @classmethod
    def _check_lat(cls, v: float | None) -> float | None:
        return _require_finite_coord(v, -90.0, 90.0)

    @field_validator("lon")
    @classmethod
    def _check_lon(cls, v: float | None) -> float | None:
        return _require_finite_coord(v, -180.0, 180.0)


class BusSchema(BaseModel):
    bus_id: str
    seats: int
    default_area_id: Optional[str] = None
    is_active: bool
    registration_no: Optional[str] = None
    driver_name: Optional[str] = None
    driver_phone: Optional[str] = None
    depot_location: Optional[str] = None
    route_name: Optional[str] = None


class BusCreateRequest(BaseModel):
    bus_id: str = Field(..., min_length=1, max_length=32)
    seats: int = Field(default=55, ge=10, le=120, description="Seats per bus (must be positive)")
    default_area_id: Optional[str] = Field(default="AREA_A", max_length=32)
    registration_no: Optional[str] = Field(default=None, max_length=32)
    driver_name: Optional[str] = Field(default=None, max_length=64)
    driver_phone: Optional[str] = Field(default=None, max_length=32)
    depot_location: Optional[str] = Field(default="VSB Campus Depot, Karudayampalayam", max_length=128)
    route_name: Optional[str] = Field(default=None, max_length=128)
    is_active: bool = True

    @field_validator("bus_id")
    @classmethod
    def _strip_bus_id(cls, v: str) -> str:
        return _require_non_empty_str(v)

    @field_validator("default_area_id", "registration_no", "driver_name", "driver_phone", "depot_location", "route_name")
    @classmethod
    def _strip_opt_fields(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return v.strip()


class BusUpdateRequest(BaseModel):
    seats: Optional[int] = Field(default=None, ge=10, le=120, description="Seats per bus (must be positive)")
    default_area_id: Optional[str] = Field(default=None, max_length=32)
    registration_no: Optional[str] = Field(default=None, max_length=32)
    driver_name: Optional[str] = Field(default=None, max_length=64)
    driver_phone: Optional[str] = Field(default=None, max_length=32)
    depot_location: Optional[str] = Field(default=None, max_length=128)
    route_name: Optional[str] = Field(default=None, max_length=128)
    is_active: Optional[bool] = None

    @field_validator("default_area_id", "registration_no", "driver_name", "driver_phone", "depot_location", "route_name")
    @classmethod
    def _strip_opt_fields(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return v.strip()

class AreaForecastItem(BaseModel):
    area_id: str
    date: str
    p50_demand: int
    p90_demand: int

class ForecastResponse(BaseModel):
    date: str
    is_exam_day: bool
    areas: List[AreaForecastItem]
    total_p50_demand: int
    total_p90_demand: int

class AllocationResponse(BaseModel):
    date: str
    status: str
    total_fleet_available: int
    total_buses_allocated: int
    baseline_allocation: Dict[str, int]
    optimized_allocation: Dict[str, int]
    metrics: Dict[str, Any]
    per_area_details: Dict[str, Any]

class SimulateRequest(BaseModel):
    sample_days: int = Field(default=7, ge=1, le=30)
