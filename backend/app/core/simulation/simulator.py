from sqlalchemy import text
from sqlalchemy.orm import Session
from backend.app.database import engine
from backend.app.config import settings
from backend.app.core.allocation.equity import compute_seating_equity
from backend.app.core.forecasting.lightgbm_model import forecaster
from backend.app.core.allocation.optimizer import fleet_allocator

BASELINE_ALLOCATION = {
    "AREA_A": 10,
    "AREA_B": 12,
    "AREA_C": 8,
    "AREA_D": 12,
    "AREA_E": 8,
}


def _evaluate_area_load(actual: int, num_buses: int, bus_capacity: int) -> tuple[int, int]:
    """
    Distributes `actual` riders evenly across `num_buses` and returns
    (standing_students, overcrowded_buses_count) without fabricated magic divisors.
    """
    if actual <= 0:
        return 0, 0
    if num_buses <= 0:
        return actual, 0
    q, rem = divmod(actual, num_buses)
    overcrowded = 0
    standing = 0
    for i in range(num_buses):
        load = q + (1 if i < rem else 0)
        if load > bus_capacity:
            overcrowded += 1
            standing += load - bus_capacity
    return standing, overcrowded


def _standing_reduction_pct(baseline_standing: int, dynamic_standing: int) -> float | None:
    """Honest % reduction vs baseline; never fabricates 100% when baseline is 0."""
    if baseline_standing > 0:
        return round(((baseline_standing - dynamic_standing) / baseline_standing) * 100.0, 1)
    if dynamic_standing == 0:
        return 0.0
    return None


class TransitSimulator:
    """
    Backtesting simulator that benchmarks the status-quo fixed bus dispatching
    against BUSify's demand-aware dynamic fleet allocation over historical dates.
    """

    def __init__(self, bus_capacity: int | None = None):
        cap = bus_capacity if bus_capacity is not None else settings.DEFAULT_BUS_CAPACITY
        if cap <= 0:
            raise ValueError(f"bus_capacity must be > 0, got {cap}.")
        self.bus_capacity = int(cap)

    def _fetch_data(
        self,
        con,
        start_date: str | None,
        end_date: str | None,
        sample_days: int,
    ) -> tuple[list[dict], dict[str, dict[str, int]]]:
        conditions = ["d.slot = 'morning'"]
        params: dict = {"limit": max(1, int(sample_days))}
        if start_date is not None:
            conditions.append("c.date >= :start_date")
            params["start_date"] = start_date
        if end_date is not None:
            conditions.append("c.date <= :end_date")
            params["end_date"] = end_date
        where_clause = " AND ".join(conditions)

        date_sql = f"""
        SELECT DISTINCT c.date, c.exam_flag, c.day_of_week
        FROM demand_obs d
        JOIN calendar c ON d.date = c.date
        WHERE {where_clause}
        ORDER BY c.date DESC
        LIMIT :limit
        """
        day_rows = [dict(r) for r in con.execute(text(date_sql), params).mappings().all()]
        if not day_rows:
            return [], {}
        day_rows.sort(key=lambda r: r["date"])

        # Fetch all area ridership for the selected dates in a single query (no N+1)
        selected_dates = [r["date"] for r in day_rows]
        placeholders = ", ".join(f":d{i}" for i in range(len(selected_dates)))
        obs_params = {f"d{i}": d for i, d in enumerate(selected_dates)}
        obs_sql = f"""
        SELECT d.date, s.area_id, SUM(d.riders) AS actual_riders
        FROM demand_obs d
        JOIN stops s ON d.stop_id = s.stop_id
        WHERE d.slot = 'morning' AND d.date IN ({placeholders})
        GROUP BY d.date, s.area_id
        """
        obs_by_date: dict[str, dict[str, int]] = {}
        for row in con.execute(text(obs_sql), obs_params).mappings().all():
            obs_by_date.setdefault(row["date"], {})[row["area_id"]] = int(row["actual_riders"] or 0)
        return day_rows, obs_by_date

    def simulate_date_range(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        sample_days: int = 10,
        db: Session | None = None,
    ) -> dict:
        """Runs day-by-day simulation comparing baseline vs dynamic allocation."""
        if db is not None:
            day_rows, obs_by_date = self._fetch_data(db, start_date, end_date, sample_days)
        else:
            with engine.connect() as con:
                day_rows, obs_by_date = self._fetch_data(con, start_date, end_date, sample_days)

        if not day_rows:
            return {
                "status": "NO_DATA",
                "message": "No historical morning observations found for the requested date range.",
                "simulated_days_count": 0,
                "summary_kpis": {},
                "daily_records": [],
            }

        daily_comparisons = []
        total_baseline_standing = 0
        total_dynamic_standing = 0
        total_baseline_overcrowded_trips = 0
        total_dynamic_overcrowded_trips = 0
        total_baseline_trips = 0
        total_dynamic_trips = 0
        total_actual_riders = 0
        base_equity_scores: list[float] = []
        dyn_equity_scores: list[float] = []
        fleet_size = sum(BASELINE_ALLOCATION.values())

        for row in day_rows:
            d_str = row["date"]
            is_exam = bool(row["exam_flag"])
            actual_by_area = obs_by_date.get(d_str)
            if not actual_by_area:
                continue

            predicted_demands = {
                a_id: forecaster.predict_for_date(d_str, a_id, exam_flag=is_exam)["p90_demand"]
                for a_id in BASELINE_ALLOCATION
            }
            alloc_result = fleet_allocator.solve(
                predicted_demands=predicted_demands,
                current_allocations=BASELINE_ALLOCATION,
                total_fleet=fleet_size,
                bus_capacity=self.bus_capacity,
            )
            dynamic_allocation = alloc_result["allocation"]

            day_actual_total = sum(actual_by_area.values())
            total_actual_riders += day_actual_total

            base_standing_day = 0
            base_overcrowded_buses = 0
            base_area_metrics = {}
            for a_id, base_buses in BASELINE_ALLOCATION.items():
                act = actual_by_area.get(a_id, 0)
                st, ov = _evaluate_area_load(act, base_buses, self.bus_capacity)
                base_standing_day += st
                base_overcrowded_buses += ov
                base_area_metrics[a_id] = {"riders": act, "capacity": base_buses * self.bus_capacity}

            dyn_standing_day = 0
            dyn_overcrowded_buses = 0
            dyn_area_metrics = {}
            for a_id, dyn_buses in dynamic_allocation.items():
                act = actual_by_area.get(a_id, 0)
                st, ov = _evaluate_area_load(act, dyn_buses, self.bus_capacity)
                dyn_standing_day += st
                dyn_overcrowded_buses += ov
                dyn_area_metrics[a_id] = {"riders": act, "capacity": dyn_buses * self.bus_capacity}

            base_eq = compute_seating_equity(base_area_metrics)["seating_equity_pct"]
            dyn_eq = compute_seating_equity(dyn_area_metrics)["seating_equity_pct"]
            if base_eq is not None and dyn_eq is not None:
                base_equity_scores.append(base_eq)
                dyn_equity_scores.append(dyn_eq)

            total_baseline_standing += base_standing_day
            total_dynamic_standing += dyn_standing_day
            total_baseline_overcrowded_trips += base_overcrowded_buses
            total_dynamic_overcrowded_trips += dyn_overcrowded_buses
            total_baseline_trips += sum(BASELINE_ALLOCATION.values())
            total_dynamic_trips += sum(dynamic_allocation.values())

            daily_comparisons.append({
                "date": d_str,
                "is_exam": is_exam,
                "actual_riders": day_actual_total,
                "baseline_standing_students": base_standing_day,
                "dynamic_standing_students": dyn_standing_day,
                "standing_reduction_pct": _standing_reduction_pct(base_standing_day, dyn_standing_day),
                "baseline_overcrowded_buses": base_overcrowded_buses,
                "dynamic_overcrowded_buses": dyn_overcrowded_buses,
                "baseline_seating_equity_pct": base_eq,
                "dynamic_seating_equity_pct": dyn_eq,
                "dynamic_reallocations_count": alloc_result["metrics"]["total_fleet_churn_adjustments"],
            })

        if not daily_comparisons:
            return {
                "status": "NO_DATA",
                "message": "No historical morning observations found for the requested date range.",
                "simulated_days_count": 0,
                "summary_kpis": {},
                "daily_records": [],
            }

        baseline_overcrowd_rate = round((total_baseline_overcrowded_trips / max(total_baseline_trips, 1)) * 100, 2)
        dynamic_overcrowd_rate = round((total_dynamic_overcrowded_trips / max(total_dynamic_trips, 1)) * 100, 2)
        overall_standing_reduction = _standing_reduction_pct(total_baseline_standing, total_dynamic_standing)

        equity_gain = None
        if base_equity_scores and dyn_equity_scores:
            equity_gain = round(
                (sum(dyn_equity_scores) / len(dyn_equity_scores))
                - (sum(base_equity_scores) / len(base_equity_scores)),
                1,
            )

        return {
            "status": "SUCCESS",
            "simulated_days_count": len(daily_comparisons),
            "summary_kpis": {
                "total_students_transported": total_actual_riders,
                "baseline_total_standing_students": total_baseline_standing,
                "dynamic_total_standing_students": total_dynamic_standing,
                "standing_students_reduction_pct": overall_standing_reduction,
                "baseline_overcrowded_trips_pct": baseline_overcrowd_rate,
                "dynamic_overcrowded_trips_pct": dynamic_overcrowd_rate,
                "service_equity_score_gain": equity_gain,
                "total_trips_analyzed": total_baseline_trips,
            },
            "daily_records": daily_comparisons,
        }


simulator = TransitSimulator()
