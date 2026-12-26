import math
from ortools.sat.python import cp_model
from backend.app.config import settings


def _largest_remainder_allocate(
    areas: list[str],
    demands: dict[str, int],
    total_fleet: int,
) -> dict[str, int]:
    """Allocates `total_fleet` non-negative integer buses summing strictly to `total_fleet`."""
    if total_fleet <= 0 or not areas:
        return {a: 0 for a in areas}
    total_demand = sum(demands[a] for a in areas)
    if total_demand <= 0:
        exact = {a: total_fleet / len(areas) for a in areas}
    else:
        exact = {a: (demands[a] / total_demand) * total_fleet for a in areas}

    alloc = {a: max(0, int(math.floor(exact[a]))) for a in areas}
    remainder = total_fleet - sum(alloc.values())
    ranked = sorted(
        areas,
        key=lambda a: (exact[a] - math.floor(exact[a]), demands[a]),
        reverse=True,
    )
    for idx in range(remainder):
        alloc[ranked[idx % len(ranked)]] += 1
    return alloc


def _build_result(
    status: str,
    areas: list[str],
    allocation: dict[str, int],
    predicted_demands: dict[str, int],
    cur_map: dict[str, int],
    total_fleet: int,
    bus_capacity: int,
    min_coverage_relaxed: bool = False,
) -> dict:
    """Unified response shape across OPTIMAL, FEASIBLE, and FALLBACK branches."""
    per_area = {}
    total_standing = 0
    total_empty = 0
    total_churn = 0

    for a in areas:
        buses = int(allocation[a])
        cap = buses * bus_capacity
        demand = int(predicted_demands[a])
        standing = max(0, demand - cap)
        empty = max(0, cap - demand)
        churn = abs(buses - int(cur_map[a]))
        total_standing += standing
        total_empty += empty
        total_churn += churn
        per_area[a] = {
            "allocated_buses": buses,
            "total_seat_capacity": cap,
            "predicted_demand_p90": demand,
            "standing_students": standing,
            "empty_seats": empty,
            "churn_from_baseline": churn,
        }

    return {
        "status": status,
        "min_coverage_relaxed": min_coverage_relaxed,
        "total_fleet_available": total_fleet,
        "total_buses_allocated": sum(allocation.values()),
        "allocation": allocation,
        "area_allocation": allocation,
        "total_standing": total_standing,
        "total_empty": total_empty,
        "total_churn": total_churn,
        "metrics": {
            "total_predicted_standing_students": total_standing,
            "total_empty_seats": total_empty,
            "total_fleet_churn_adjustments": total_churn,
        },
        "per_area_details": per_area,
    }


def _normalize_min_coverage(
    areas: list[str],
    min_coverage: dict[str, int] | None,
    total_fleet: int,
) -> tuple[dict[str, int], bool]:
    """Clamps per-area minimum coverage so sum(min_coverage) <= total_fleet."""
    norm_min = {
        a: max(0, int(min_coverage.get(a, 2))) if min_coverage is not None else 2
        for a in areas
    }
    sum_min = sum(norm_min.values())
    if sum_min <= total_fleet:
        return norm_min, False
    clamped = _largest_remainder_allocate(areas, norm_min, total_fleet)
    return clamped, True


class FleetAllocationOptimizer:
    """
    Solves optimal bus fleet distribution across geographic zones using OR-Tools CP-SAT.
    Minimizes standing students (p90 demand), excess empty seats, and operational churn.
    """

    def __init__(self, total_fleet: int | None = None, bus_capacity: int | None = None):
        fleet = total_fleet if total_fleet is not None else settings.TOTAL_FLEET_SIZE
        cap = bus_capacity if bus_capacity is not None else settings.DEFAULT_BUS_CAPACITY
        if fleet < 0:
            raise ValueError(f"total_fleet must be >= 0, got {fleet}.")
        if cap <= 0:
            raise ValueError(f"bus_capacity must be > 0, got {cap}.")
        self.total_fleet = int(fleet)
        self.bus_capacity = int(cap)
        self.w_standing = settings.WEIGHT_STANDING_PENALTY
        self.w_empty = settings.WEIGHT_EMPTY_SEAT_PENALTY
        self.w_churn = settings.WEIGHT_CHURN_PENALTY

    def solve(
        self,
        predicted_demands: dict[str, int],
        current_allocations: dict[str, int] | None = None,
        min_coverage: dict[str, int] | None = None,
        total_fleet: int | None = None,
        bus_capacity: int | None = None,
    ) -> dict:
        """Solves the Integer Program with optional per-call fleet/capacity overrides."""
        if not predicted_demands:
            raise ValueError("predicted_demands must contain at least one area.")

        fleet = self.total_fleet if total_fleet is None else int(total_fleet)
        cap = self.bus_capacity if bus_capacity is None else int(bus_capacity)
        if fleet < 0:
            raise ValueError(f"total_fleet must be >= 0, got {fleet}.")
        if cap <= 0:
            raise ValueError(f"bus_capacity must be > 0, got {cap}.")

        areas = list(predicted_demands.keys())
        clean_demands: dict[str, int] = {}
        for a in areas:
            val = predicted_demands[a]
            if not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0:
                raise ValueError(f"Demand for area '{a}' must be finite and >= 0, got {val}.")
            clean_demands[a] = int(round(val))

        default_cur = fleet // len(areas)
        cur_map = {
            a: max(0, int(current_allocations.get(a, default_cur)))
            if current_allocations is not None
            else default_cur
            for a in areas
        }

        if fleet == 0:
            zero_alloc = {a: 0 for a in areas}
            return _build_result(
                "FALLBACK_PROPORTIONAL",
                areas,
                zero_alloc,
                clean_demands,
                cur_map,
                fleet,
                cap,
                min_coverage_relaxed=True,
            )

        norm_min, min_relaxed = _normalize_min_coverage(areas, min_coverage, fleet)

        model = cp_model.CpModel()
        n, s, e, d = {}, {}, {}, {}
        max_cap = fleet * cap

        for a in areas:
            d_val = clean_demands[a]
            n[a] = model.NewIntVar(norm_min[a], fleet, f"buses_{a}")
            s[a] = model.NewIntVar(0, max(d_val, 1), f"standing_{a}")
            e[a] = model.NewIntVar(0, max(max_cap, 1), f"empty_{a}")
            d[a] = model.NewIntVar(0, max(fleet, abs(fleet - cur_map[a]), cur_map[a]), f"churn_{a}")

            model.Add(s[a] + cap * n[a] >= d_val)
            model.Add(e[a] - cap * n[a] >= -d_val)
            model.Add(d[a] >= n[a] - cur_map[a])
            model.Add(d[a] >= cur_map[a] - n[a])

        model.Add(sum(n[a] for a in areas) <= fleet)
        model.Minimize(
            sum(
                self.w_standing * s[a] + self.w_empty * e[a] + self.w_churn * d[a]
                for a in areas
            )
        )

        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = 10.0
        status = solver.Solve(model)

        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            fallback_alloc = _largest_remainder_allocate(areas, clean_demands, fleet)
            return _build_result(
                "FALLBACK_PROPORTIONAL",
                areas,
                fallback_alloc,
                clean_demands,
                cur_map,
                fleet,
                cap,
                min_coverage_relaxed=min_relaxed,
            )

        optimized_alloc = {a: int(solver.Value(n[a])) for a in areas}
        if min_relaxed:
            status_label = "FEASIBLE_RELAXED"
        else:
            status_label = "OPTIMAL" if status == cp_model.OPTIMAL else "FEASIBLE"

        return _build_result(
            status_label,
            areas,
            optimized_alloc,
            clean_demands,
            cur_map,
            fleet,
            cap,
            min_coverage_relaxed=min_relaxed,
        )


fleet_allocator = FleetAllocationOptimizer()
