import math
import pandas as pd
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session
from backend.app.database import engine


def _apportion_largest_remainder(total: int, weights: list[float]) -> list[int]:
    """Apportions integer `total` across `weights` preserving exact sum."""
    if total <= 0 or not weights:
        return [0] * len(weights)
    w_sum = sum(weights)
    if w_sum <= 0.0:
        return [0] * len(weights)

    exact = [(w / w_sum) * total for w in weights]
    alloc = [int(math.floor(x)) for x in exact]
    remainder = total - sum(alloc)
    ranked = sorted(
        range(len(weights)),
        key=lambda i: (exact[i] - alloc[i], weights[i], -i),
        reverse=True,
    )
    for k in range(remainder):
        alloc[ranked[k % len(ranked)]] += 1
    return alloc


def _resolve_active_academic_year(con, academic_year: str | None) -> str | None:
    if academic_year is not None and academic_year.strip():
        return academic_year.strip()
    row = con.execute(text("SELECT MAX(academic_year) FROM registrations")).fetchone()
    return row[0] if row and row[0] is not None else None


def get_stop_weights_for_area(
    area_id: str,
    academic_year: str | None = None,
    db: Session | None = None,
) -> list[dict]:
    """
    Computes the proportional registration share for each stop within a given area
    for the active academic year.
    """
    if db is not None:
        return _fetch_stop_weights(db, area_id, academic_year)
    with engine.connect() as con:
        return _fetch_stop_weights(con, area_id, academic_year)


def _fetch_stop_weights(
    con,
    area_id: str,
    academic_year: str | None,
) -> list[dict]:
    active_year = _resolve_active_academic_year(con, academic_year)
    if active_year is not None:
        query = """
        SELECT
            s.stop_id,
            s.name,
            s.lat,
            s.lon,
            s.sequence_order,
            COUNT(r.reg_id) AS registered_count
        FROM stops s
        LEFT JOIN registrations r
            ON s.stop_id = r.stop_id AND r.academic_year = :academic_year
        WHERE s.area_id = :area_id
        GROUP BY s.stop_id, s.name, s.lat, s.lon, s.sequence_order
        ORDER BY s.sequence_order ASC
        """
        params = {"area_id": area_id, "academic_year": active_year}
    else:
        query = """
        SELECT
            s.stop_id,
            s.name,
            s.lat,
            s.lon,
            s.sequence_order,
            COUNT(r.reg_id) AS registered_count
        FROM stops s
        LEFT JOIN registrations r ON s.stop_id = r.stop_id
        WHERE s.area_id = :area_id
        GROUP BY s.stop_id, s.name, s.lat, s.lon, s.sequence_order
        ORDER BY s.sequence_order ASC
        """
        params = {"area_id": area_id}

    rows = con.execute(text(query), params).mappings().all()
    if not rows:
        return []

    records = [dict(r) for r in rows]
    for rec in records:
        rec["registered_count"] = int(rec.get("registered_count") or 0)
    total_area_regs = sum(rec["registered_count"] for rec in records)

    for rec in records:
        rec["weight"] = (
            rec["registered_count"] / float(total_area_regs)
            if total_area_regs > 0
            else 0.0
        )
    return records


def disaggregate_area_demand(
    area_id: str,
    area_p50: int,
    area_p90: int,
    academic_year: str | None = None,
    db: Session | None = None,
) -> list[dict]:
    """
    Distributes area-level quantile demand forecasts down to each stop
    using exact largest-remainder integer apportionment.

    Raises:
        ValueError: if area_p90 < area_p50.
        HTTPException(422): if demand is negative, area has no stops, or area
            has zero registrations with positive demand.
    """
    if area_p50 < 0 or area_p90 < 0:
        raise HTTPException(
            status_code=422,
            detail=f"Area demand cannot be negative: p50={area_p50}, p90={area_p90}.",
        )
    if area_p90 < area_p50:
        raise ValueError(
            f"area_p90 ({area_p90}) must be >= area_p50 ({area_p50}) for area '{area_id}'."
        )

    stops = get_stop_weights_for_area(area_id, academic_year=academic_year, db=db)
    if not stops:
        raise HTTPException(
            status_code=422,
            detail=f"Area {area_id} has no stops. Cannot disaggregate demand.",
        )

    total_regs = sum(s.get("registered_count", 0) for s in stops)
    if total_regs == 0 and (area_p50 > 0 or area_p90 > 0):
        raise HTTPException(
            status_code=422,
            detail=f"Area {area_id} has zero student registrations. Cannot disaggregate positive demand.",
        )

    weights = [float(s["weight"]) for s in stops]
    p50_alloc = _apportion_largest_remainder(int(area_p50), weights)
    delta_alloc = _apportion_largest_remainder(int(area_p90 - area_p50), weights)

    results = []
    for s, stop_p50, stop_delta in zip(stops, p50_alloc, delta_alloc):
        results.append({
            "stop_id": s["stop_id"],
            "name": s["name"],
            "lat": s["lat"],
            "lon": s["lon"],
            "sequence_order": s.get("sequence_order"),
            "area_id": area_id,
            "registered_count": s["registered_count"],
            "p50_riders": stop_p50,
            "p90_riders": stop_p50 + stop_delta,
        })
    return results
