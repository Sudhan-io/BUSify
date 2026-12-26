"""
test_audit_regressions.py — Targeted regression suite for critical/high audit fixes.

Covers optimizer fallback contract, equity overcrowding & falsy bus_id=0,
VRP overflow & evening dropoff routing, disaggregator sum conservation,
HMAC anonymizer, simulator bounds & zero-baseline honesty, LightGBM holiday
short-circuit, and API auth/validation/minimal health invariants.
"""

import hashlib
import hmac

import pytest

from backend.app.core.allocation.equity import compute_seating_equity
from backend.app.core.allocation.optimizer import (
    FleetAllocationOptimizer,
    _largest_remainder_allocate,
)
from backend.app.core.data.anonymizer import hash_student_id
from backend.app.core.forecasting.disaggregator import disaggregate_area_demand
from backend.app.core.forecasting.lightgbm_model import forecaster
from backend.app.core.routing.vrp_solver import CapacitatedVRPSolver
from backend.app.core.simulation.simulator import (
    TransitSimulator,
    _standing_reduction_pct,
)


# ─── Optimizer ────────────────────────────────────────────────────────────────

def test_optimizer_fallback_proportional_tiny_fleet_non_negative_and_unified():
    demands = {"AREA_A": 120, "AREA_B": 90, "AREA_C": 60, "AREA_D": 30, "AREA_E": 10}
    alloc = _largest_remainder_allocate(list(demands.keys()), demands, total_fleet=2)
    assert all(v >= 0 for v in alloc.values())
    assert sum(alloc.values()) == 2

    opt = FleetAllocationOptimizer(total_fleet=2, bus_capacity=55)
    res = opt.solve(demands, min_coverage={a: 2 for a in demands})
    assert all(v >= 0 for v in res["allocation"].values())
    assert sum(res["allocation"].values()) == 2
    assert res["min_coverage_relaxed"] is True
    assert "metrics" in res
    assert {
        "total_predicted_standing_students",
        "total_empty_seats",
        "total_fleet_churn_adjustments",
    } <= set(res["metrics"].keys())
    assert res["total_standing"] == res["metrics"]["total_predicted_standing_students"]
    assert res["total_empty"] == res["metrics"]["total_empty_seats"]
    assert res["total_churn"] == res["metrics"]["total_fleet_churn_adjustments"]
    assert set(res["per_area_details"].keys()) == set(demands.keys())


def test_optimizer_zero_fleet_uses_unified_metrics_schema():
    demands = {"AREA_A": 100, "AREA_B": 50}
    opt = FleetAllocationOptimizer(total_fleet=0, bus_capacity=55)
    res = opt.solve(demands)
    assert res["status"] == "FALLBACK_PROPORTIONAL"
    assert res["allocation"] == {"AREA_A": 0, "AREA_B": 0}
    assert res["metrics"]["total_predicted_standing_students"] == 150
    assert res["total_standing"] == 150
    assert set(res["per_area_details"].keys()) == set(demands.keys())


# ─── Equity ───────────────────────────────────────────────────────────────────

def test_equity_uniform_overcrowding_penalized():
    result = compute_seating_equity({
        "AREA_A": {"riders": 150, "capacity": 100},
        "AREA_B": {"riders": 150, "capacity": 100},
    })
    assert result["equity_status"] == "OVERCROWDED"
    assert result["overcrowded_area_count"] == 2
    assert result["max_area_utilization_pct"] == 150.0
    assert result["seating_equity_pct"] is not None
    assert result["seating_equity_pct"] < 100.0


def test_equity_falsy_bus_id_zero_not_dropped_and_deduplicated():
    result = compute_seating_equity({
        "AREA_A": {
            "riders": 50,
            "buses": [
                {"bus_id": 0, "seats": 50},
                {"bus_id": 0, "seats": 50},  # duplicate falsy id must NOT double capacity
            ],
        },
        "AREA_B": {
            "riders": 50,
            "buses": [{"bus_id": 1, "seats": 50}],
        },
    })
    assert result["measured_areas_count"] == 2
    assert result["per_area_utilization_pct"]["AREA_A"] == 100.0
    assert result["per_area_utilization_pct"]["AREA_B"] == 100.0
    assert result["equity_status"] == "VALID"


# ─── VRP Solver ───────────────────────────────────────────────────────────────

def test_vrp_overflow_reports_partial_or_infeasible_with_unserved_riders():
    solver = CapacitatedVRPSolver(bus_capacity=50)
    stops = [
        {"stop_id": "S1", "name": "Stop 1", "lat": 10.95, "lon": 78.08, "p90_riders": 40},
        {"stop_id": "S2", "name": "Stop 2", "lat": 10.96, "lon": 78.09, "p90_riders": 40},
        {"stop_id": "S3", "name": "Stop 3", "lat": 10.97, "lon": 78.10, "p90_riders": 40},
    ]
    res = solver.solve(
        area_id="AREA_A",
        stops=stops,
        num_buses=1,
        include_road_geometry=False,
    )
    assert res["status"] in ("PARTIAL", "INFEASIBLE")
    assert res["unserved_riders"] > 0
    assert res["total_riders_served"] + res["unserved_riders"] == 120


def test_vrp_evening_drop_computes_real_metrics_and_respects_departure_time():
    solver = CapacitatedVRPSolver(bus_capacity=55)
    stops = [
        {"stop_id": "S1", "name": "Stop 1", "lat": 10.95, "lon": 78.08, "p90_riders": 20},
        {"stop_id": "S2", "name": "Stop 2", "lat": 10.97, "lon": 78.10, "p90_riders": 20},
    ]
    res = solver.solve(
        area_id="AREA_A",
        stops=stops,
        num_buses=1,
        include_road_geometry=False,
        direction="EVENING_DROP",
        departure_time="17:15",
    )
    assert res["direction"] == "EVENING_DROP"
    assert res["status"] in ("SUCCESS", "PARTIAL")
    assert len(res["routes"]) >= 1
    route = res["routes"][0]
    assert route["total_distance_km"] > 0
    assert route["itinerary"][0]["node_type"] == "depot_departure"
    assert route["itinerary"][0]["time"] == "17:15"


# ─── Disaggregator ────────────────────────────────────────────────────────────

def test_disaggregator_preserves_exact_sums_and_rejects_inverted_quantiles():
    res = disaggregate_area_demand("AREA_A", area_p50=333, area_p90=407)
    assert sum(r["p50_riders"] for r in res) == 333
    assert sum(r["p90_riders"] for r in res) == 407
    assert all(r["p90_riders"] >= r["p50_riders"] for r in res)

    with pytest.raises(ValueError, match="must be >= area_p50"):
        disaggregate_area_demand("AREA_A", area_p50=120, area_p90=100)


# ─── Anonymizer ───────────────────────────────────────────────────────────────

def test_anonymizer_uses_hmac_sha256_and_rejects_empty_salt():
    salt = "super-secret-salt-value"
    expected = hmac.new(salt.encode("utf-8"), b"21CS104", hashlib.sha256).hexdigest()
    assert hash_student_id("21cs104", salt=salt) == expected

    with pytest.raises(ValueError, match="salt"):
        hash_student_id("21CS104", salt="")
    with pytest.raises(ValueError, match="salt"):
        hash_student_id("21CS104", salt="   ")


# ─── Simulator ────────────────────────────────────────────────────────────────

def test_simulator_zero_baseline_never_fabricates_100_pct():
    assert _standing_reduction_pct(0, 0) == 0.0
    assert _standing_reduction_pct(0, 12) is None
    assert _standing_reduction_pct(20, 0) == 100.0


def test_simulator_honors_start_and_end_dates():
    sim = TransitSimulator(bus_capacity=55)
    # Far future range with no morning demand rows must return NO_DATA honestly
    res = sim.simulate_date_range(start_date="2099-01-01", end_date="2099-01-10", sample_days=5)
    assert res["status"] == "NO_DATA"
    assert res["simulated_days_count"] == 0
    assert res["daily_records"] == []


# ─── LightGBM Holiday Short-Circuit ───────────────────────────────────────────

def test_lightgbm_sunday_returns_zero_demand_holiday():
    # 2026-10-18 is a Sunday
    pred = forecaster.predict_for_date("2026-10-18", "AREA_A")
    assert pred["p50_demand"] == 0
    assert pred["p90_demand"] == 0
    assert pred["is_holiday"] is True


# ─── API & Auth Hardening ─────────────────────────────────────────────────────

def test_api_non_ascii_password_returns_401_not_500(client):
    res = client.post(
        "/api/auth/token",
        json={"username": "admin", "password": "pässwörd-日本語"},
    )
    assert res.status_code == 401


def test_api_invalid_date_returns_422(client):
    assert client.get("/api/forecast?date=not-a-date").status_code == 422
    assert client.get("/api/allocation?date=2026-13-45").status_code == 422
    assert client.get("/api/workflow/operational-manifest?date=bad-date").status_code == 422


def test_api_admin_endpoints_reject_unauthenticated(client):
    sim_res = client.post("/api/simulate", json={"sample_days": 1})
    assert sim_res.status_code == 401

    csv_res = client.post(
        "/api/workflow/upload-stops-csv",
        data={"csv_text": "stop_name,zone,student_count\nTest,AREA_A,10\n"},
    )
    assert csv_res.status_code == 401


def test_api_delete_referenced_stop_returns_409(client, admin_headers):
    res = client.delete("/api/stops/ST-A01", headers=admin_headers)
    assert res.status_code == 409


def test_api_health_minimal_payload_no_osrm_leak(client):
    res = client.get("/api/health")
    assert res.status_code == 200
    body = res.json()
    assert body == {"status": "ok"}
    assert "osrm_url" not in body
    assert "osrm" not in str(body).lower()


def test_vrp_and_routes_weekend_no_demand_short_circuit(client):
    solver = CapacitatedVRPSolver(bus_capacity=55)
    vrp_res = solver.solve(area_id="AREA_A", stops=[], num_buses=2, include_road_geometry=False)
    assert vrp_res["status"] == "NO_DEMAND"
    assert vrp_res["routes"] == []

    # 2026-10-18 is a Sunday -> API short-circuits to NO_DEMAND without OSRM call
    api_res = client.get("/api/routes?area_id=AREA_A&date=2026-10-18")
    assert api_res.status_code == 200
    assert api_res.json()["status"] == "NO_DEMAND"
    assert api_res.json()["routes"] == []
