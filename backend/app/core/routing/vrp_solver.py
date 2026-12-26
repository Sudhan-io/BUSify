from datetime import datetime, timedelta
import math

from ortools.constraint_solver import routing_enums_pb2
from ortools.constraint_solver import pywrapcp

from backend.app.config import settings
from backend.app.core.routing.matrix_service import (
    haversine_distance_meters,
    matrix_service,
)
from backend.app.core.routing.road_geometry_service import road_geometry_service
from backend.app.core.schedule_utils import to_time

MAX_TRAVEL_TIME_CAP_MINUTES = 60


def _haversine_route_km(itinerary: list[dict]) -> float:
    """Cumulative detour-adjusted Haversine distance (km) from an itinerary."""
    total_m = 0.0
    coords = [(s["lat"], s["lon"]) for s in itinerary if "lat" in s and "lon" in s]
    for i in range(len(coords) - 1):
        total_m += haversine_distance_meters(
            coords[i][0], coords[i][1], coords[i + 1][0], coords[i + 1][1]
        )
    return round((total_m * settings.ROAD_DETOUR_INDEX) / 1000.0, 2)


def _boarding_dwell_seconds(demand: int) -> int:
    """Realistic per-stop morning boarding dwell clamped to [30s, 180s]."""
    return min(180, max(30, int(demand) * 2))


def _dropoff_dwell_seconds(demand: int) -> int:
    """Realistic per-stop evening dropoff dwell clamped to [30s, 120s]."""
    return min(120, max(30, int(demand) * 2))


def _parse_time_dt(value: str, fallback: str | None = None) -> datetime:
    """Parses a schedule string via schedule_utils.to_time into today's datetime."""
    parsed = to_time(value)
    if parsed is None and fallback is not None:
        parsed = to_time(fallback)
    if parsed is None:
        raise ValueError(f"Invalid schedule time '{value}'.")
    return datetime(2000, 1, 1, parsed.hour, parsed.minute, parsed.second)


def _resolve_evening_departure(target_arrival_time: str, departure_time: str | None) -> datetime:
    """Uses explicit departure_time if given, afternoon target_arrival_time if >=12:00, else 16:30."""
    if departure_time is not None and str(departure_time).strip():
        return _parse_time_dt(departure_time)
    parsed = to_time(target_arrival_time)
    if parsed is not None and parsed.hour >= 12:
        return datetime(2000, 1, 1, parsed.hour, parsed.minute, parsed.second)
    return _parse_time_dt("16:30")


def _bus_code(area_id: str, vehicle_idx: int) -> str:
    """Collision-free bus code using the full area_id."""
    return f"BUS-{area_id}-{vehicle_idx + 1:02d}"


def _build_morning_itinerary(
    node_sequence: list[int],
    dur_matrix: list[list[int]],
    sanitized_stops: list[dict],
    demands: list[int],
    depot_coords: tuple[float, float],
    target_dt: datetime,
    earliest_dt: datetime,
) -> tuple[list[dict], int, bool, float]:
    """
    Backward-schedules morning pickups with boarding dwell.
    If backward subtraction crosses `earliest_dt`, shifts the schedule forward
    so stops remain monotonically spaced and reports exact shortfall minutes.
    """
    n = len(node_sequence)
    arr_times: list[datetime] = [target_dt] * n
    total_dwell_sec = 0

    for i in range(n - 2, -1, -1):
        curr_node = node_sequence[i]
        next_node = node_sequence[i + 1]
        leg_sec = int(dur_matrix[curr_node][next_node])
        dwell_sec = _boarding_dwell_seconds(demands[curr_node]) if curr_node != 0 else 0
        total_dwell_sec += dwell_sec
        arr_times[i] = arr_times[i + 1] - timedelta(seconds=leg_sec + dwell_sec)

    shortfall_sec = max(0.0, (earliest_dt - arr_times[0]).total_seconds())
    schedule_feasible = shortfall_sec <= 0.0
    if not schedule_feasible:
        shift = timedelta(seconds=shortfall_sec)
        arr_times = [t + shift for t in arr_times]

    steps: list[dict] = []
    rolling_pax = 0
    for i, node in enumerate(node_sequence):
        t_str = arr_times[i].strftime("%H:%M")
        if node == 0 and i == 0:
            steps.append({
                "node_type": "depot_departure",
                "name": f"{settings.COLLEGE_NAME} (Depot Out)",
                "time": t_str,
                "arrival_time": t_str,
                "lat": depot_coords[0],
                "lon": depot_coords[1],
                "boarded": 0,
                "cumulative_passengers": 0,
            })
        elif node == 0 and i == n - 1:
            steps.append({
                "node_type": "depot_arrival",
                "name": settings.COLLEGE_NAME,
                "time": t_str,
                "arrival_time": t_str,
                "lat": depot_coords[0],
                "lon": depot_coords[1],
                "boarded": 0,
                "cumulative_passengers": rolling_pax,
            })
        else:
            stop_obj = sanitized_stops[node - 1]
            boarded = demands[node]
            rolling_pax += boarded
            steps.append({
                "node_type": "pickup_stop",
                "stop_id": stop_obj["stop_id"],
                "name": stop_obj["name"],
                "time": t_str,
                "arrival_time": t_str,
                "lat": stop_obj["lat"],
                "lon": stop_obj["lon"],
                "boarded": boarded,
                "dwell_seconds": _boarding_dwell_seconds(boarded),
                "registered_count": stop_obj.get("registered_count"),
                "p90_riders": stop_obj.get("p90_riders", boarded),
                "cumulative_passengers": rolling_pax,
            })

    return steps, total_dwell_sec, schedule_feasible, round(shortfall_sec / 60.0, 1)


def _build_evening_itinerary(
    pickup_nodes: list[int],
    dist_matrix: list[list[int]],
    dur_matrix: list[list[int]],
    sanitized_stops: list[dict],
    demands: list[int],
    depot_coords: tuple[float, float],
    departure_dt: datetime,
    route_load: int,
) -> tuple[list[dict], int, int, bool]:
    """
    Forward-schedules evening dropoffs using the real distance/duration matrices,
    returning to campus depot with true evening distance, duration, and feasibility.
    """
    evening_order = [0] + list(reversed(pickup_nodes)) + [0]
    cur_dt = departure_dt
    running_pax = route_load
    total_dist_m = 0
    total_dur_sec = 0
    steps: list[dict] = [{
        "node_type": "depot_departure",
        "name": f"{settings.COLLEGE_NAME} (Campus Dismissal)",
        "time": cur_dt.strftime("%H:%M"),
        "arrival_time": cur_dt.strftime("%H:%M"),
        "lat": depot_coords[0],
        "lon": depot_coords[1],
        "boarded": 0,
        "disembarked": 0,
        "cumulative_passengers": route_load,
    }]

    for i in range(len(evening_order) - 1):
        u = evening_order[i]
        v = evening_order[i + 1]
        leg_dist = int(dist_matrix[u][v])
        leg_dur = int(dur_matrix[u][v])
        total_dist_m += leg_dist
        total_dur_sec += leg_dur
        cur_dt += timedelta(seconds=leg_dur)

        if v == 0:
            t_str = cur_dt.strftime("%H:%M")
            steps.append({
                "node_type": "depot_arrival",
                "name": f"{settings.COLLEGE_NAME} (Depot Return)",
                "time": t_str,
                "arrival_time": t_str,
                "lat": depot_coords[0],
                "lon": depot_coords[1],
                "boarded": 0,
                "disembarked": 0,
                "cumulative_passengers": 0,
            })
        else:
            stop_obj = sanitized_stops[v - 1]
            drop_count = demands[v]
            dwell_sec = _dropoff_dwell_seconds(drop_count)
            t_str = cur_dt.strftime("%H:%M")
            running_pax = max(0, running_pax - drop_count)
            steps.append({
                "node_type": "dropoff_stop",
                "stop_id": stop_obj["stop_id"],
                "name": stop_obj["name"],
                "time": t_str,
                "arrival_time": t_str,
                "lat": stop_obj["lat"],
                "lon": stop_obj["lon"],
                "boarded": 0,
                "disembarked": drop_count,
                "dwell_seconds": dwell_sec,
                "cumulative_passengers": running_pax,
                "registered_count": stop_obj.get("registered_count"),
                "p90_riders": stop_obj.get("p90_riders", drop_count),
            })
            cur_dt += timedelta(seconds=dwell_sec)
            total_dur_sec += dwell_sec

    schedule_feasible = (cur_dt - departure_dt).total_seconds() <= 3 * 3600
    return steps, total_dist_m, total_dur_sec, schedule_feasible


class CapacitatedVRPSolver:
    """
    Solves the Capacitated Vehicle Routing Problem (CVRP) for a single area.
    Supports heterogeneous vehicle capacities, realistic boarding/dropoff dwell,
    honest unserved-rider reporting, and real-matrix evening dropoff routing.
    """

    def __init__(self, bus_capacity: int | None = None):
        cap = bus_capacity if bus_capacity is not None else settings.DEFAULT_BUS_CAPACITY
        if cap <= 0:
            raise ValueError(f"bus_capacity must be > 0, got {cap}.")
        self.bus_capacity = int(cap)

    def _preprocess_stops(self, stops: list[dict], split_threshold: int) -> list[dict]:
        """Splits stops exceeding `split_threshold` into virtual pickup batches."""
        processed_stops = []
        threshold = max(1, int(split_threshold))
        for s in stops:
            demand = max(0, int(s.get("p90_riders", 10)))
            if demand == 0:
                continue
            if demand <= threshold:
                processed_stops.append(dict(s))
            else:
                part = 1
                while demand > 0:
                    current_chunk = min(demand, threshold)
                    virtual_stop = dict(s)
                    virtual_stop["stop_id"] = f"{s['stop_id']}_P{part}"
                    virtual_stop["name"] = f"{s['name']} (Batch {part})"
                    virtual_stop["p90_riders"] = current_chunk
                    virtual_stop["is_split"] = True
                    processed_stops.append(virtual_stop)
                    demand -= current_chunk
                    part += 1
        return processed_stops

    def _resolve_capacities(
        self,
        num_buses: int,
        vehicle_capacities: list[int] | None,
    ) -> list[int]:
        if vehicle_capacities is None:
            return [self.bus_capacity] * num_buses
        if len(vehicle_capacities) != num_buses:
            raise ValueError(
                f"vehicle_capacities length ({len(vehicle_capacities)}) "
                f"must equal num_buses ({num_buses})."
            )
        caps = [int(c) for c in vehicle_capacities]
        if any(c <= 0 for c in caps):
            raise ValueError("All vehicle capacities must be > 0.")
        return caps

    def solve(
        self,
        area_id: str,
        stops: list[dict],
        num_buses: int,
        college_depot: tuple[float, float] | None = None,
        target_arrival_time: str = "08:30",
        include_road_geometry: bool = True,
        direction: str = "MORNING_PICKUP",
        vehicle_capacities: list[int] | None = None,
        departure_time: str | None = None,
    ) -> dict:
        """Solves CVRP with split delivery support and honest feasibility reporting."""
        if num_buses <= 0:
            return {
                "status": "ERROR",
                "message": "At least one bus must be allocated.",
                "area_id": area_id,
                "direction": direction,
                "buses_utilized": 0,
                "buses_allocated": 0,
                "total_riders_served": 0,
                "unserved_riders": sum(max(0, int(s.get("p90_riders", 0))) for s in stops),
                "unserved_by_stop": {
                    s["stop_id"]: int(s.get("p90_riders", 0))
                    for s in stops
                    if int(s.get("p90_riders", 0)) > 0
                },
                "total_distance_km": 0.0,
                "routes": [],
            }

        caps = self._resolve_capacities(num_buses, vehicle_capacities)
        depot_coords = college_depot or (settings.COLLEGE_DEPOT_LAT, settings.COLLEGE_DEPOT_LON)
        sanitized_stops = self._preprocess_stops(stops, min(caps))
        if not sanitized_stops:
            return {
                "status": "NO_DEMAND",
                "area_id": area_id,
                "direction": direction,
                "buses_utilized": 0,
                "buses_allocated": num_buses,
                "total_riders_served": 0,
                "unserved_riders": 0,
                "unserved_by_stop": {},
                "total_distance_km": 0.0,
                "routes": [],
            }

        all_coords = [depot_coords] + [(s["lat"], s["lon"]) for s in sanitized_stops]
        num_nodes = len(all_coords)
        demands = [0] + [int(s.get("p90_riders", 0)) for s in sanitized_stops]

        dist_matrix, dur_matrix = matrix_service.get_matrices(all_coords)

        manager = pywrapcp.RoutingIndexManager(num_nodes, num_buses, 0)
        routing = pywrapcp.RoutingModel(manager)

        def distance_callback(from_index, to_index):
            return dist_matrix[manager.IndexToNode(from_index)][manager.IndexToNode(to_index)]

        transit_cb = routing.RegisterTransitCallback(distance_callback)
        routing.SetArcCostEvaluatorOfAllVehicles(transit_cb)

        def demand_callback(from_index):
            return demands[manager.IndexToNode(from_index)]

        demand_cb = routing.RegisterUnaryTransitCallback(demand_callback)
        routing.AddDimensionWithVehicleCapacity(demand_cb, 0, caps, True, "Capacity")

        search_params = pywrapcp.DefaultRoutingSearchParameters()
        search_params.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
        search_params.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
        search_params.time_limit.seconds = 1

        solution = routing.SolveWithParameters(search_params)
        if not solution:
            return self._heuristic_fallback_routes(
                area_id=area_id,
                stops=sanitized_stops,
                num_buses=num_buses,
                depot_coords=depot_coords,
                target_arrival_time=target_arrival_time,
                include_road_geometry=include_road_geometry,
                direction=direction,
                vehicle_capacities=caps,
                departure_time=departure_time,
            )

        routes = []
        target_dt = _parse_time_dt(target_arrival_time)
        earliest_dt = _parse_time_dt(settings.EARLIEST_ROUTE_DEPARTURE)
        evening_dep_dt = (
            _resolve_evening_departure(target_arrival_time, departure_time)
            if direction == "EVENING_DROP"
            else None
        )

        for vehicle_id in range(num_buses):
            index = routing.Start(vehicle_id)
            route_dist_m = 0
            route_dur_sec = 0
            node_sequence = []
            while not routing.IsEnd(index):
                node = manager.IndexToNode(index)
                node_sequence.append(node)
                prev_index = index
                index = solution.Value(routing.NextVar(index))
                route_dist_m += routing.GetArcCostForVehicle(prev_index, index, vehicle_id)
                route_dur_sec += dur_matrix[node][manager.IndexToNode(index)]
            node_sequence.append(0)

            visited = [idx for idx in node_sequence if idx != 0]
            if not visited:
                continue

            route_load = sum(demands[idx] for idx in visited)
            if direction == "EVENING_DROP" and evening_dep_dt is not None:
                scheduled_steps, route_dist_m, route_dur_sec, schedule_feasible = _build_evening_itinerary(
                    visited, dist_matrix, dur_matrix, sanitized_stops, demands,
                    depot_coords, evening_dep_dt, route_load,
                )
                shortfall_mins = 0.0
            else:
                scheduled_steps, dwell_sec, schedule_feasible, shortfall_mins = _build_morning_itinerary(
                    node_sequence, dur_matrix, sanitized_stops, demands,
                    depot_coords, target_dt, earliest_dt,
                )
                route_dur_sec += dwell_sec

            waypoints = [(s["lat"], s["lon"]) for s in scheduled_steps if "lat" in s and "lon" in s]
            road_coords = (
                road_geometry_service.get_road_geometry(waypoints)
                if include_road_geometry
                else [[lat, lon] for lat, lon in waypoints]
            )
            dur_mins = round(route_dur_sec / 60.0, 1)
            veh_cap = caps[vehicle_id]

            routes.append({
                "bus_index": vehicle_id + 1,
                "bus_code": _bus_code(area_id, vehicle_id),
                "capacity": veh_cap,
                "total_riders": route_load,
                "utilization_pct": round((route_load / veh_cap) * 100.0, 1),
                "total_distance_km": round(route_dist_m / 1000.0, 2),
                "total_duration_minutes": dur_mins,
                "direction": direction,
                "commute_comfort_certified": dur_mins <= MAX_TRAVEL_TIME_CAP_MINUTES,
                "schedule_feasible": schedule_feasible,
                "schedule_shortfall_minutes": shortfall_mins,
                "max_travel_time_cap": MAX_TRAVEL_TIME_CAP_MINUTES,
                "stop_count": len(visited),
                "itinerary": scheduled_steps,
                "road_geometry": road_coords,
            })

        return {
            "status": "SUCCESS",
            "area_id": area_id,
            "direction": direction,
            "buses_utilized": len(routes),
            "buses_allocated": num_buses,
            "total_riders_served": sum(r["total_riders"] for r in routes),
            "unserved_riders": 0,
            "unserved_by_stop": {},
            "total_distance_km": round(sum(r["total_distance_km"] for r in routes), 2),
            "routes": routes,
        }

    def _heuristic_fallback_routes(
        self,
        area_id: str,
        stops: list[dict],
        num_buses: int,
        depot_coords: tuple[float, float],
        target_arrival_time: str,
        include_road_geometry: bool = True,
        direction: str = "MORNING_PICKUP",
        vehicle_capacities: list[int] | None = None,
        departure_time: str | None = None,
    ) -> dict:
        """
        Capacity-constrained fallback using corridor sequence order.
        Never drops students silently: reports PARTIAL or INFEASIBLE with
        exact unserved counts and per-stop shortfalls.
        """
        caps = self._resolve_capacities(num_buses, vehicle_capacities)
        buses_chunks: list[list[dict]] = [[] for _ in range(num_buses)]
        bus_loads = [0] * num_buses
        unserved_by_stop: dict[str, int] = {}

        sorted_stops = sorted(
            stops,
            key=lambda s: (s.get("sequence_order") or 9999, s.get("stop_id", "")),
        )

        for s in sorted_stops:
            rem = max(0, int(s.get("p90_riders", 10)))
            for b_idx in range(num_buses):
                if rem <= 0:
                    break
                avail = caps[b_idx] - bus_loads[b_idx]
                if avail > 0:
                    take = min(rem, avail)
                    chunk = dict(s)
                    chunk["p90_riders"] = take
                    buses_chunks[b_idx].append(chunk)
                    bus_loads[b_idx] += take
                    rem -= take
            if rem > 0:
                sid = str(s.get("stop_id", "UNKNOWN"))
                unserved_by_stop[sid] = unserved_by_stop.get(sid, 0) + rem

        speed_mps = (settings.AVERAGE_BUS_SPEED_KMH * 1000.0) / 3600.0

        def _seg_dist_dur(a: tuple[float, float], b: tuple[float, float]) -> tuple[int, int]:
            road_m = int(round(haversine_distance_meters(a[0], a[1], b[0], b[1]) * settings.ROAD_DETOUR_INDEX))
            return road_m, int(round(road_m / speed_mps))

        routes = []
        target_dt = _parse_time_dt(target_arrival_time)
        earliest_dt = _parse_time_dt(settings.EARLIEST_ROUTE_DEPARTURE)
        evening_dep_dt = (
            _resolve_evening_departure(target_arrival_time, departure_time)
            if direction == "EVENING_DROP"
            else None
        )

        for b_idx, chunk in enumerate(buses_chunks):
            if not chunk:
                continue
            chunk = sorted(chunk, key=lambda s: (s.get("sequence_order") or 9999, s.get("stop_id", "")))
            total_load = bus_loads[b_idx]
            veh_cap = caps[b_idx]

            # Build small local matrix for this bus's nodes: 0=depot, 1..k=stops
            local_coords = [depot_coords] + [(s["lat"], s["lon"]) for s in chunk]
            m = len(local_coords)
            local_dist = [[0] * m for _ in range(m)]
            local_dur = [[0] * m for _ in range(m)]
            for i in range(m):
                for j in range(m):
                    if i != j:
                        dm, ts = _seg_dist_dur(local_coords[i], local_coords[j])
                        local_dist[i][j] = dm
                        local_dur[i][j] = ts
            local_demands = [0] + [int(s["p90_riders"]) for s in chunk]

            if direction == "EVENING_DROP" and evening_dep_dt is not None:
                itinerary, dist_m, dur_sec, schedule_feasible = _build_evening_itinerary(
                    list(range(1, m)), local_dist, local_dur, chunk, local_demands,
                    depot_coords, evening_dep_dt, total_load,
                )
                shortfall_mins = 0.0
            else:
                node_seq = [0] + list(range(1, m)) + [0]
                itinerary, dwell_sec, schedule_feasible, shortfall_mins = _build_morning_itinerary(
                    node_seq, local_dur, chunk, local_demands,
                    depot_coords, target_dt, earliest_dt,
                )
                dist_m = sum(local_dist[node_seq[i]][node_seq[i + 1]] for i in range(len(node_seq) - 1))
                dur_sec = sum(local_dur[node_seq[i]][node_seq[i + 1]] for i in range(len(node_seq) - 1)) + dwell_sec

            waypoints = [(s["lat"], s["lon"]) for s in itinerary if "lat" in s and "lon" in s]
            road_coords = (
                road_geometry_service.get_road_geometry(waypoints)
                if include_road_geometry
                else [[lat, lon] for lat, lon in waypoints]
            )
            route_km = round(dist_m / 1000.0, 2) if dist_m > 0 else _haversine_route_km(itinerary)
            dur_mins = round(dur_sec / 60.0, 1)

            routes.append({
                "bus_index": b_idx + 1,
                "bus_code": _bus_code(area_id, b_idx),
                "capacity": veh_cap,
                "total_riders": total_load,
                "utilization_pct": round((total_load / veh_cap) * 100.0, 1),
                "total_distance_km": route_km,
                "total_duration_minutes": dur_mins,
                "direction": direction,
                "commute_comfort_certified": dur_mins <= MAX_TRAVEL_TIME_CAP_MINUTES,
                "schedule_feasible": schedule_feasible,
                "schedule_shortfall_minutes": shortfall_mins,
                "max_travel_time_cap": MAX_TRAVEL_TIME_CAP_MINUTES,
                "stop_count": len(chunk),
                "itinerary": itinerary,
                "road_geometry": road_coords,
            })

        total_served = sum(r["total_riders"] for r in routes)
        total_unserved = sum(unserved_by_stop.values())
        if total_unserved == 0:
            status = "SUCCESS"
        elif total_served == 0:
            status = "INFEASIBLE"
        else:
            status = "PARTIAL"

        return {
            "status": status,
            "area_id": area_id,
            "direction": direction,
            "buses_utilized": len(routes),
            "buses_allocated": num_buses,
            "total_riders_served": total_served,
            "unserved_riders": total_unserved,
            "unserved_by_stop": unserved_by_stop,
            "total_distance_km": round(sum(r["total_distance_km"] for r in routes), 2),
            "routes": routes,
        }


vrp_solver = CapacitatedVRPSolver()
