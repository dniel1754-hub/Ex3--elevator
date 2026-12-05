"""Discrete-Event Simulator (DES) for multi-elevator buildings.

Features
--------
* Deterministic ``heapq`` priority queue ordered by ``(time_s, seq_id, event_type, payload)``.
* Event types: ``CALL_ARRIVAL``, ``ELEVATOR_ARRIVAL``, ``DOOR_OPENED``,
  ``DOOR_CLOSED``, ``DOOR_OBSTRUCTION_CLEARED``, ``IDLE_PARKING_TRIGGER``.
* Exact kinematic motion via :class:`shared.physics.MotionModel`, including
  mid-flight re-targeting when a reachable stop is inserted.
* Seeded per-passenger boarding/alighting times (``max(min, gauss(mean, std))``).
* Full-elevator handling (Contract Sec. 9): generates ``<base>_retry<k>`` at
  the exact stop time and immediately syncs ``ElevatorState`` to the allocator.
* Optional door obstruction sensor (``enable_door_sensor`` flag, default ``False``)
  plus manual ``block_door(elevator_id, duration_s)`` for Live Web UI testing.
* Smart Event-Driven ``ElevatorState`` sync: pushed *only* on stop completion
  drift (``> drift_threshold_s``), transition to ``IDLE``, or anomalies
  (door obstruction / clearance / full-car denial).
* Supports both batch ``run()`` (writes ``output.csv`` + optional ``trace.jsonl``)
  and incremental ``step()`` for Live WebSocket streaming.
"""

from __future__ import annotations

import heapq
import json
import math
import random
import statistics
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from pc.config_loader import (
    ContractError,
    ContractValidator,
    sort_requests,
    write_output_csv,
)
from shared.allocator import (
    DOWN,
    KIND_PARK,
    KIND_TASK,
    KIND_TURN,
    UP,
    ElevatorAllocator,
    Pax,
    base_request_id,
    can_board,
    is_full,
    look_next_stop,
    look_stop_order,
    serve_stop,
)
from shared.models import ElevatorSpec, ElevatorState, Request, Response, SimulationConfig
from shared.physics import MotionSegment

# Contract DES event names
CALL_ARRIVAL = "CALL_ARRIVAL"
ELEVATOR_ARRIVAL = "ELEVATOR_ARRIVAL"
DOOR_OPENED = "DOOR_OPENED"
DOOR_CLOSED = "DOOR_CLOSED"
DOOR_OBSTRUCTION_CLEARED = "DOOR_OBSTRUCTION_CLEARED"
IDLE_PARKING_TRIGGER = "IDLE_PARKING_TRIGGER"

EPS = 1e-9


@dataclass
class SimulationResult:
    output_rows: list[dict[str, Any]]
    metrics: dict[str, Any]
    sync_counts: dict[str, int]
    retries: int
    total_events: int
    trace: list[dict[str, Any]] = field(default_factory=list)
    alloc_latencies_ms: list[float] = field(default_factory=list)
    wall_time_s: float = 0.0


class SimulatedElevator:
    """Physical truth state of one elevator car inside :class:`DESSimulator`."""

    def __init__(self, spec: ElevatorSpec, avg_weight_kg: float = 75.0, routing_mode: str = "look"):
        self.spec = spec
        self.avg_weight_kg = avg_weight_kg
        self.routing_mode = routing_mode

        self.pos: float = float(spec.initial_floor)
        self.vel: float = 0.0
        self.direction: int = 0
        self.status: str = "IDLE"  # IDLE | MOVING | PARKING | OPENING | OPEN | BLOCKED | CLOSING

        self.segment: Optional[MotionSegment] = None
        self.seg_start_t: float = 0.0
        self.target_floor: Optional[int] = None
        self.target_kind: Optional[int] = None
        self.arrive_dir: int = 0

        self.waiting: list[Pax] = []
        self.onboard: list[Pax] = []
        self.persons: int = 0
        self.load_kg: float = 0.0

        self.move_token: int = 0
        self.door_token: int = 0
        self.park_token: int = 0

        self.predicted_close_t: Optional[float] = None
        self.door_blocked: bool = False
        self.door_blocked_until: Optional[float] = None
        self.pending_block_duration: Optional[float] = None
        self.dwell_remaining_s: float = 0.0
        self.door_open_since: Optional[float] = None
        self.door_dwell_end_t: Optional[float] = None

        self.stops_count: int = 0
        self.total_distance: float = 0.0
        self.busy_time_s: float = 0.0
        self._busy_since: Optional[float] = None

    def mark_busy(self, t: float) -> None:
        if self._busy_since is None:
            self._busy_since = t

    def mark_idle(self, t: float) -> None:
        if self._busy_since is not None:
            self.busy_time_s += max(0.0, t - self._busy_since)
            self._busy_since = None

    def position_and_velocity(self, t: float) -> tuple[float, float]:
        if self.segment is not None:
            dt = max(0.0, t - self.seg_start_t)
            return self.segment.position(dt), self.segment.velocity(dt)
        return self.pos, 0.0

    def last_passed_floor(self, t: float) -> int:
        pos, vel = self.position_and_velocity(t)
        if vel > 1e-7:
            f = int(math.floor(pos + 1e-7))
        elif vel < -1e-7:
            f = int(math.ceil(pos - 1e-7))
        else:
            f = int(round(pos))
        return max(self.spec.floors.min_floor, min(self.spec.floors.max_floor, f))

    def is_full(self) -> bool:
        return is_full(self.spec, self.persons, self.load_kg, self.avg_weight_kg)

    def queue_snapshot(self, t: float) -> list[int]:
        if not self.waiting and not self.onboard:
            return []
        if self.routing_mode == "fcfs":
            out: list[int] = []
            for p in self.onboard:
                if not out or out[-1] != p.dst:
                    out.append(p.dst)
            for p in self.waiting:
                if not out or out[-1] != p.src:
                    out.append(p.src)
                if out[-1] != p.dst:
                    out.append(p.dst)
            return out
        pos, vel = self.position_and_velocity(t)
        return look_stop_order(
            self.spec,
            pos,
            vel,
            self.direction,
            self.waiting,
            self.onboard,
            self.persons,
            self.load_kg,
            self.avg_weight_kg,
        )

    def to_elevator_state(self, t: float, include_door_status: bool = False) -> ElevatorState:
        ds: Optional[str] = None
        if include_door_status:
            if self.door_blocked or self.status == "BLOCKED":
                ds = "blocked"
            elif self.status in ("OPENING", "OPEN", "CLOSING"):
                ds = "open"
            else:
                ds = "closed"
        return ElevatorState(
            elevator_id=self.spec.id,
            time_s=t,
            floor=self.last_passed_floor(t),
            queue=self.queue_snapshot(t),
            persons=self.persons,
            load_kg=round(self.load_kg, 3),
            door_status=ds,
        )

    def next_stop(self, t: float) -> Optional[tuple[int, int, int]]:
        """Choose next physical target under configured routing discipline."""
        pos, vel = self.position_and_velocity(t)
        if self.routing_mode == "fcfs":
            if self.segment is not None and self.target_kind == KIND_TASK:
                return (self.target_floor, self.direction, KIND_TASK)  # type: ignore[return-value]
            if self.onboard:
                f = self.onboard[0].dst
            elif self.waiting:
                f = self.waiting[0].src
            else:
                return None
            if abs(f - pos) < 1e-7 and abs(vel) < 1e-7:
                return (f, 0, KIND_TASK)
            return (f, UP if f > pos else DOWN, KIND_TASK)
        return look_next_stop(
            self.spec,
            pos,
            vel,
            self.direction,
            self.waiting,
            self.onboard,
            self.is_full(),
        )

    def ui_snapshot(self, t: float, dedicated_to: Optional[int] = None) -> dict[str, Any]:
        pos, vel = self.position_and_velocity(t)
        return {
            "id": self.spec.id,
            "position": round(pos, 4),
            "floor": self.last_passed_floor(t),
            "velocity": round(vel, 4),
            "direction": self.direction,
            "status": self.status,
            "target_floor": self.target_floor,
            "persons": self.persons,
            "max_persons": self.spec.max_persons,
            "load_kg": round(self.load_kg, 1),
            "max_weight_kg": self.spec.max_weight_kg,
            "waiting_count": len(self.waiting),
            "onboard_destinations": sorted({p.dst for p in self.onboard}),
            "queue": self.queue_snapshot(t)[:12],
            "door_blocked": self.door_blocked or self.pending_block_duration is not None,
            "pending_block": self.pending_block_duration is not None,
            "stops_count": self.stops_count,
            "dedicated_to": dedicated_to,
        }


def _percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * p
    lo = int(math.floor(k))
    hi = int(math.ceil(k))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def compute_metrics(
    output_rows: list[dict[str, Any]],
    requests: list[Request],
    config: SimulationConfig,
    t_max_s: float = 60.0,
    alloc_latencies_ms: Optional[list[float]] = None,
    sync_counts: Optional[dict[str, int]] = None,
) -> dict[str, Any]:
    """Compute passenger & fleet KPIs from contract ``output.csv`` rows.

    When a request is retried (``R1_retry1``), wait & total times are measured
    from the *original* request arrival time so retries never hide delay.
    """
    req_by_id = {r.request_id: r for r in requests}
    served_pick: dict[str, float] = {}
    served_drop: dict[str, float] = {}
    retries = 0
    stop_keys: set[tuple[str, int, int]] = set()
    elev_stops: dict[str, set[tuple[int, int]]] = {e.id: set() for e in config.building.elevators}

    for row in output_rows:
        rid = row["request_id"]
        ev = row["event"]
        t = float(row["time_s"])
        base = base_request_id(rid)
        if ev == "ASSIGN" and rid != base:
            retries += 1
        elif ev == "PICKUP":
            served_pick[base] = t
            tk = int(round(t * 1000))
            stop_keys.add((row["elevator_id"], int(row["floor"]), tk))
            if row["elevator_id"] in elev_stops:
                elev_stops[row["elevator_id"]].add((int(row["floor"]), tk))
        elif ev == "DROPOFF":
            served_drop[base] = t
            tk = int(round(t * 1000))
            stop_keys.add((row["elevator_id"], int(row["floor"]), tk))
            if row["elevator_id"] in elev_stops:
                elev_stops[row["elevator_id"]].add((int(row["floor"]), tk))

    totals: list[float] = []
    waits: list[float] = []
    rides: list[float] = []
    excesses: list[float] = []
    sla_violations = 0
    makespan = 0.0

    for base, drop_t in served_drop.items():
        req = req_by_id.get(base)
        if req is None or base not in served_pick:
            continue
        pick_t = served_pick[base]
        w_total = max(0.0, drop_t - req.time_s)
        w_wait = max(0.0, pick_t - req.time_s)
        w_ride = max(0.0, drop_t - pick_t)
        feas = config.building.elevators_serving(req.src, req.dst)
        t_direct = min(e.motion.travel_time(abs(req.dst - req.src)) for e in feas) if feas else 0.0
        totals.append(w_total)
        waits.append(w_wait)
        rides.append(w_ride)
        excesses.append(max(0.0, w_total - t_direct))
        if w_wait > t_max_s + 1e-6:
            sla_violations += 1
        if drop_t > makespan:
            makespan = drop_t

    totals_s = sorted(totals)
    waits_s = sorted(waits)
    n_served = len(totals)

    def _avg(xs: list[float]) -> float:
        return round(sum(xs) / len(xs), 3) if xs else 0.0

    metrics: dict[str, Any] = {
        "num_requests": len(requests),
        "num_served": n_served,
        "num_retries": retries,
        "avg_total_time_s": _avg(totals),
        "median_total_time_s": round(statistics.median(totals_s), 3) if totals_s else 0.0,
        "p95_total_time_s": round(_percentile(totals_s, 0.95), 3),
        "max_total_time_s": round(totals_s[-1], 3) if totals_s else 0.0,
        "avg_wait_time_s": _avg(waits),
        "median_wait_time_s": round(statistics.median(waits_s), 3) if waits_s else 0.0,
        "p95_wait_time_s": round(_percentile(waits_s, 0.95), 3),
        "max_wait_time_s": round(waits_s[-1], 3) if waits_s else 0.0,
        "avg_ride_time_s": _avg(rides),
        "avg_excess_delay_s": _avg(excesses),
        "sla_violations": sla_violations,
        "sla_threshold_s": t_max_s,
        "total_stops": len(stop_keys),
        "stops_per_elevator": {eid: len(s) for eid, s in elev_stops.items()},
        "makespan_s": round(makespan, 3),
        "total_time_histogram": _build_histogram(totals_s, bins=10),
        "wait_time_histogram": _build_histogram(waits_s, bins=10),
    }
    if alloc_latencies_ms:
        sl = sorted(alloc_latencies_ms)
        metrics["avg_alloc_ms"] = round(sum(sl) / len(sl), 4)
        metrics["p95_alloc_ms"] = round(_percentile(sl, 0.95), 4)
        metrics["max_alloc_ms"] = round(sl[-1], 4)
    else:
        metrics["avg_alloc_ms"] = 0.0
        metrics["p95_alloc_ms"] = 0.0
        metrics["max_alloc_ms"] = 0.0
    if sync_counts is not None:
        metrics["sync_counts"] = dict(sync_counts)
        metrics["total_syncs"] = sum(sync_counts.values())
    return metrics


def _build_histogram(sorted_vals: list[float], bins: int = 10) -> list[dict[str, Any]]:
    if not sorted_vals:
        return []
    lo = 0.0
    hi = max(sorted_vals[-1], 1.0)
    width = (hi - lo) / bins
    counts = [0] * bins
    for v in sorted_vals:
        idx = min(bins - 1, int((v - lo) / width))
        counts[idx] += 1
    return [
        {"from": round(lo + i * width, 1), "to": round(lo + (i + 1) * width, 1), "count": counts[i]}
        for i in range(bins)
    ]


class DESSimulator:
    """Discrete-Event elevator building simulator."""

    def __init__(
        self,
        config: SimulationConfig,
        allocator: ElevatorAllocator,
        requests: Optional[list[Request]] = None,
        *,
        drift_threshold_s: float = 0.25,
        enable_idle_parking: bool = False,
        idle_cooldown_s: Optional[float] = None,
        enable_door_sensor: bool = False,
        door_obstruction_prob: float = 0.08,
        door_obstruction_min_s: float = 3.0,
        door_obstruction_max_s: float = 10.0,
        record_trace: bool = False,
        routing_mode: str = "auto",
        person_weight_kg: float = 75.0,
        validate_requests: bool = True,
    ):
        self.config = config
        self.allocator = allocator
        self.drift_threshold_s = float(drift_threshold_s)
        self.enable_idle_parking = bool(enable_idle_parking)
        self.idle_cooldown_s = (
            float(allocator.params.idle_cooldown_s)
            if idle_cooldown_s is None
            else float(idle_cooldown_s)
        )
        self.enable_door_sensor = bool(enable_door_sensor)
        self.door_obstruction_prob = float(door_obstruction_prob)
        self.door_obstruction_min_s = float(door_obstruction_min_s)
        self.door_obstruction_max_s = float(door_obstruction_max_s)
        self.record_trace = bool(record_trace)
        self.person_weight_kg = float(person_weight_kg)

        rm = routing_mode.lower()
        if rm == "auto":
            rm = "fcfs" if getattr(allocator, "name", "") == "fcfs" else "look"
        if rm not in ("look", "fcfs"):
            raise ValueError("routing_mode must be 'auto', 'look', or 'fcfs'")
        self.routing_mode = rm

        self.rng = random.Random(config.seed)
        self.now: float = 0.0
        self._seq: int = 0
        self._heap: list[tuple[float, int, str, dict[str, Any]]] = []

        self.elevators: dict[str, SimulatedElevator] = {}
        self.elevator_order: list[str] = []
        for spec in config.building.elevators:
            self.elevators[spec.id] = SimulatedElevator(spec, self.person_weight_kg, self.routing_mode)
            self.elevator_order.append(spec.id)

        self.requests: list[Request] = []
        self._orig_time: dict[str, float] = {}
        self._retry_count: dict[str, int] = {}
        self.retries: int = 0
        self.total_events: int = 0
        self.output_rows: list[dict[str, Any]] = []
        self.trace: list[dict[str, Any]] = []
        self.recent_events: list[dict[str, Any]] = []
        self.alloc_latencies_ms: list[float] = []
        self.sync_counts: dict[str, int] = {
            "drift": 0,
            "idle": 0,
            "obstruction": 0,
            "obstruction_cleared": 0,
            "full_car": 0,
        }
        self._manual_block_counter: int = 0

        # Initialize allocator with a clean contract config copy
        self.allocator.init(config)

        if requests:
            sorted_reqs = sort_requests(list(requests))
            if validate_requests:
                errs = ContractValidator.request_errors(sorted_reqs, config, check_sorted=True)
                if errs:
                    raise ContractError(errs)
            for req in sorted_reqs:
                self.add_request(req, validate=False)

    # ---- heap helpers -------------------------------------------------
    def _push(self, time_s: float, event_type: str, payload: dict[str, Any]) -> None:
        self._seq += 1
        heapq.heappush(self._heap, (float(time_s), self._seq, event_type, payload))

    def has_pending_events(self) -> bool:
        return bool(self._heap)

    def next_event_time(self) -> Optional[float]:
        return self._heap[0][0] if self._heap else None

    def add_request(self, request: Request, validate: bool = True) -> None:
        """Schedule a request (used at init and for live call injection)."""
        if validate:
            errs = ContractValidator.request_errors([request], self.config, check_sorted=False)
            if errs:
                raise ContractError(errs)
        base = base_request_id(request.request_id)
        if base == request.request_id:
            self.requests.append(request)
            self._orig_time.setdefault(base, request.time_s)
        self._push(request.time_s, CALL_ARRIVAL, {"request": request})

    # ---- logging & sync -----------------------------------------------
    def _emit_output(self, rid: str, t: float, src: int, dst: int, eid: str, event: str, floor: int) -> None:
        row = {
            "request_id": rid,
            "time_s": round(t, 6),
            "src": src,
            "dst": dst,
            "elevator_id": eid,
            "event": event,
            "floor": floor,
        }
        self.output_rows.append(row)
        self._log_recent(event, t, eid, floor, "%s %d→%d" % (rid, src, dst))

    def _emit_trace(self, event_type: str, t: float, **data: Any) -> None:
        if not self.record_trace:
            return
        rec = {"type": event_type, "time_s": round(t, 4)}
        rec.update(data)
        self.trace.append(rec)

    def _log_recent(self, kind: str, t: float, eid: str, floor: int, detail: str) -> None:
        self.recent_events.append(
            {"time_s": round(t, 2), "type": kind, "elevator_id": eid, "floor": floor, "detail": detail}
        )
        if len(self.recent_events) > 80:
            self.recent_events = self.recent_events[-80:]

    def _sync_state(self, elev: SimulatedElevator, t: float, reason: str, force_door_status: bool = False) -> None:
        include_ds = force_door_status or self.enable_door_sensor or elev.door_blocked
        state = elev.to_elevator_state(t, include_door_status=include_ds)
        self.allocator.on_elevator_state_update(state)
        self.sync_counts[reason] = self.sync_counts.get(reason, 0) + 1
        self._emit_trace(
            "STATE_SYNC",
            t,
            elevator_id=elev.spec.id,
            reason=reason,
            floor=state.floor,
            queue=state.queue,
            persons=state.persons,
            door_status=state.door_status,
        )
        if reason in ("obstruction", "obstruction_cleared", "full_car"):
            self._log_recent("SYNC:" + reason.upper(), t, elev.spec.id, state.floor, "q=%s" % state.queue[:5])

    # ---- movement & dispatch ------------------------------------------
    def _start_move(self, elev: SimulatedElevator, t: float, target: int, direction: int, kind: int) -> None:
        pos, vel = elev.position_and_velocity(t)
        if elev.segment is not None:
            # accumulate travelled distance up to retarget instant
            elev.total_distance += abs(pos - elev.segment.p0)
        seg = elev.spec.motion.plan(pos, vel, target)
        elev.move_token += 1
        elev.park_token += 1
        elev.pos = pos
        elev.vel = vel
        elev.segment = seg
        elev.seg_start_t = t
        elev.target_floor = target
        elev.target_kind = kind
        elev.direction = direction if direction != 0 else (UP if target >= pos else DOWN)
        elev.status = "PARKING" if kind == KIND_PARK else "MOVING"
        if kind != KIND_PARK:
            elev.mark_busy(t)
        t_arr = t + seg.duration
        self._push(
            t_arr,
            ELEVATOR_ARRIVAL,
            {
                "elevator_id": elev.spec.id,
                "token": elev.move_token,
                "floor": target,
                "kind": kind,
                "arrive_dir": elev.direction,
            },
        )
        self._emit_trace(
            "MOVE",
            t,
            elevator_id=elev.spec.id,
            from_pos=round(pos, 4),
            u0=round(vel, 4),
            to_floor=target,
            end_time_s=round(t_arr, 4),
            kind="park" if kind == KIND_PARK else ("turn" if kind == KIND_TURN else "task"),
            persons=elev.persons,
            motion=seg.to_dict(),
        )

    def _begin_door_open(self, elev: SimulatedElevator, t: float, floor: int, arrive_dir: int) -> None:
        elev.pos = float(floor)
        elev.vel = 0.0
        elev.segment = None
        elev.target_floor = floor
        elev.target_kind = KIND_TASK
        elev.arrive_dir = arrive_dir
        elev.status = "OPENING"
        elev.door_token += 1
        elev.park_token += 1
        elev.mark_busy(t)
        t_open = t + elev.spec.door_open_s
        self._push(
            t_open,
            DOOR_OPENED,
            {"elevator_id": elev.spec.id, "token": elev.door_token, "floor": floor},
        )
        self._emit_trace(
            "DOOR_OPENING",
            t,
            elevator_id=elev.spec.id,
            floor=floor,
            open_time_s=round(t_open, 4),
            persons=elev.persons,
        )

    def _dispatch_elevator(self, elev: SimulatedElevator, t: float) -> None:
        if elev.status in ("OPENING", "OPEN", "BLOCKED", "CLOSING"):
            return
        nxt = elev.next_stop(t)
        if nxt is None:
            if elev.segment is None:
                was_busy = elev.status != "IDLE"
                elev.status = "IDLE"
                elev.direction = 0
                elev.target_floor = None
                elev.target_kind = None
                elev.mark_idle(t)
                if was_busy and self.enable_idle_parking:
                    self._schedule_parking(elev, t)
            return
        target, td, kind = nxt
        pos, vel = elev.position_and_velocity(t)
        if elev.segment is not None:
            if elev.target_floor == target and elev.target_kind == kind:
                return
            self._start_move(elev, t, target, td, kind)
            return
        if kind == KIND_TASK and abs(target - pos) < 1e-7 and abs(vel) < 1e-7:
            self._begin_door_open(elev, t, target, td)
        else:
            self._start_move(elev, t, target, td, kind)

    def _schedule_parking(self, elev: SimulatedElevator, t: float) -> None:
        elev.park_token += 1
        self._push(
            t + self.idle_cooldown_s,
            IDLE_PARKING_TRIGGER,
            {"elevator_id": elev.spec.id, "token": elev.park_token},
        )

    # ---- door obstruction (manual / sensor) ---------------------------
    def block_door(self, elevator_id: str, duration_s: float = 8.0) -> dict[str, Any]:
        """Manually inject a door obstruction on ``elevator_id`` at ``self.now``."""
        elev = self.elevators.get(elevator_id)
        if elev is None:
            raise ValueError("Unknown elevator_id '%s'" % elevator_id)
        duration_s = max(0.5, float(duration_s))
        t = self.now
        if elev.status in ("OPEN", "CLOSING", "BLOCKED"):
            elev.door_token += 1
            if elev.door_dwell_end_t is not None and elev.door_dwell_end_t > t:
                elev.dwell_remaining_s = max(elev.dwell_remaining_s, elev.door_dwell_end_t - t)
            self._activate_door_block(elev, t, duration_s, manual=True)
            return {"elevator_id": elevator_id, "mode": "immediate", "until_s": round(t + duration_s, 2)}
        if elev.status == "IDLE":
            elev.park_token += 1
            elev.door_token += 1
            elev.dwell_remaining_s = 0.0
            elev.predicted_close_t = t
            self._activate_door_block(elev, t, duration_s, manual=True)
            return {"elevator_id": elevator_id, "mode": "immediate_idle", "until_s": round(t + duration_s, 2)}
        # MOVING / PARKING / OPENING: arm blockage for the next stop's DOOR_OPENED
        elev.pending_block_duration = duration_s
        self._log_recent("DOOR_ARM", t, elevator_id, elev.last_passed_floor(t), "block %.1fs at next stop" % duration_s)
        return {"elevator_id": elevator_id, "mode": "armed_next_stop", "duration_s": duration_s}

    def _activate_door_block(self, elev: SimulatedElevator, t: float, duration_s: float, manual: bool = False) -> None:
        elev.status = "BLOCKED"
        elev.door_blocked = True
        elev.door_blocked_until = t + duration_s
        elev.mark_busy(t)
        elev.door_token += 1
        self._push(
            t + duration_s,
            DOOR_OBSTRUCTION_CLEARED,
            {"elevator_id": elev.spec.id, "token": elev.door_token, "floor": int(round(elev.pos))},
        )
        self._emit_trace(
            "DOOR_BLOCKED",
            t,
            elevator_id=elev.spec.id,
            floor=int(round(elev.pos)),
            duration_s=round(duration_s, 3),
            manual=manual,
        )
        self._sync_state(elev, t, "obstruction", force_door_status=True)

    # ---- event handlers -----------------------------------------------
    def _handle_call_batch(self, batch: list[Request], t: float) -> None:
        if len(batch) > 1:
            batch = self.allocator.order_requests(batch, t)
        for req in batch:
            t0 = time.perf_counter()
            resp: Response = self.allocator.allocate(req)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            self.alloc_latencies_ms.append(dt_ms)

            # Contract Rule 8 validation
            errs = ContractValidator.response_errors([(req, resp)], self.config)
            if errs:
                raise ContractError(errs)

            elev = self.elevators[resp.elevator_id]
            base = base_request_id(req.request_id)
            t_orig = self._orig_time.get(base, req.time_s)
            pax = Pax(req.request_id, req.time_s, req.src, req.dst, self.person_weight_kg, t_orig)
            elev.waiting.append(pax)
            self._emit_output(req.request_id, t, req.src, req.dst, resp.elevator_id, "ASSIGN", req.src)

            dbg = self.allocator.debug_info()
            self._emit_trace(
                "ASSIGN",
                t,
                request_id=req.request_id,
                src=req.src,
                dst=req.dst,
                elevator_id=resp.elevator_id,
                alloc_ms=round(dt_ms, 4),
                rho=dbg.get("rho"),
                hotspots=dbg.get("hotspots"),
                dedication=dbg.get("dedication"),
            )
            self._dispatch_elevator(elev, t)

    def _handle_arrival(self, payload: dict[str, Any], t: float) -> None:
        elev = self.elevators[payload["elevator_id"]]
        if payload["token"] != elev.move_token:
            return  # superseded by mid-flight re-target
        floor = int(payload["floor"])
        kind = payload["kind"]
        if elev.segment is not None:
            elev.total_distance += abs(floor - elev.segment.p0)
        elev.pos = float(floor)
        elev.vel = 0.0
        elev.segment = None
        elev.target_floor = None
        elev.target_kind = None

        if kind == KIND_PARK:
            elev.status = "IDLE"
            elev.direction = 0
            self._emit_trace("PARKED", t, elevator_id=elev.spec.id, floor=floor)
            self._sync_state(elev, t, "idle")
            return
        if kind == KIND_TURN:
            elev.status = "IDLE" if (not elev.waiting and not elev.onboard) else "MOVING"
            elev.direction = int(payload["arrive_dir"])
            self._dispatch_elevator(elev, t)
            return
        self._begin_door_open(elev, t, floor, int(payload["arrive_dir"]))

    def _serve_fcfs(self, elev: SimulatedElevator, floor: int):
        alight = [p for p in elev.onboard if p.dst == floor]
        persons = max(0, elev.persons - len(alight))
        load = max(0.0, elev.load_kg - sum(p.weight for p in alight))
        board: list[Pax] = []
        denied: list[Pax] = []
        remaining_on = [p for p in elev.onboard if p.dst != floor]
        if not remaining_on and elev.waiting and elev.waiting[0].src == floor:
            p = elev.waiting[0]
            if can_board(elev.spec, persons, load, p.weight):
                board.append(p)
                persons += 1
                load += p.weight
            else:
                denied.append(p)
        new_dir = 0
        if board:
            new_dir = board[0].dir
        elif remaining_on:
            new_dir = UP if remaining_on[0].dst > floor else DOWN
        elif elev.waiting:
            f_next = elev.waiting[0].src
            new_dir = UP if f_next > floor else (DOWN if f_next < floor else 0)
        return alight, board, denied, new_dir, persons, load

    def _sample_boarding(self, spec: ElevatorSpec, count: int) -> float:
        if count <= 0 or spec.boarding_mean_s <= 0:
            return 0.0
        total = 0.0
        for _ in range(count):
            if spec.boarding_std_s > 0:
                s = self.rng.gauss(spec.boarding_mean_s, spec.boarding_std_s)
            else:
                s = spec.boarding_mean_s
            total += max(spec.boarding_min_s, s)
        return total

    def _handle_door_opened(self, payload: dict[str, Any], t: float) -> None:
        elev = self.elevators[payload["elevator_id"]]
        if payload["token"] != elev.door_token:
            return
        floor = int(payload["floor"])
        elev.stops_count += 1
        elev.status = "OPEN"
        elev.door_open_since = t

        if self.routing_mode == "fcfs":
            alight, board, denied, new_dir, persons, load = self._serve_fcfs(elev, floor)
        else:
            alight, board, denied, new_dir, persons, load = serve_stop(
                elev.spec, floor, elev.arrive_dir, elev.waiting, elev.onboard, elev.persons, elev.load_kg
            )

        alight_ids = {p.rid for p in alight}
        board_ids = {p.rid for p in board}
        denied_ids = {p.rid for p in denied}

        elev.onboard = [p for p in elev.onboard if p.rid not in alight_ids] + board
        elev.waiting = [p for p in elev.waiting if p.rid not in board_ids and p.rid not in denied_ids]
        elev.persons = persons
        elev.load_kg = load
        elev.direction = new_dir

        for p in alight:
            p.t_drop = t
            self._emit_output(p.rid, t, p.src, p.dst, elev.spec.id, "DROPOFF", floor)
        for p in board:
            p.t_pickup = t
            self._emit_output(p.rid, t, p.src, p.dst, elev.spec.id, "PICKUP", floor)

        self._emit_trace(
            "DOOR_OPENED",
            t,
            elevator_id=elev.spec.id,
            floor=floor,
            alighted=[p.rid for p in alight],
            boarded=[p.rid for p in board],
            denied=[p.rid for p in denied],
            persons=elev.persons,
            load_kg=round(elev.load_kg, 2),
        )

        # Contract Sec. 9: Full-elevator retry handling
        if denied:
            self._sync_state(elev, t, "full_car")
            retry_reqs: list[Request] = []
            for p in denied:
                base = base_request_id(p.rid)
                k = self._retry_count.get(base, 0) + 1
                self._retry_count[base] = k
                self.retries += 1
                new_rid = "%s_retry%d" % (base, k)
                retry_reqs.append(Request(new_rid, t, p.src, p.dst))
                self._emit_trace(
                    "RETRY",
                    t,
                    old_request_id=p.rid,
                    new_request_id=new_rid,
                    elevator_id=elev.spec.id,
                    floor=floor,
                )
            for rr in retry_reqs:
                self._push(t, CALL_ARRIVAL, {"request": rr})

        n_move = len(alight) + len(board)
        spec = elev.spec
        dwell_actual = spec.fixed_dwell_s + self._sample_boarding(spec, n_move)
        dwell_pred = spec.fixed_dwell_s + n_move * spec.boarding_mean_s
        elev.predicted_close_t = t + dwell_pred + spec.door_close_s
        elev.dwell_remaining_s = dwell_actual
        elev.door_dwell_end_t = t + dwell_actual

        # Check armed manual block or stochastic door obstruction sensor
        block_dur: Optional[float] = None
        manual = False
        if elev.pending_block_duration is not None:
            block_dur = elev.pending_block_duration
            elev.pending_block_duration = None
            manual = True
        elif (
            self.enable_door_sensor
            and self.door_obstruction_prob > 0
            and n_move > 0
            and self.rng.random() < self.door_obstruction_prob
        ):
            block_dur = self.rng.uniform(self.door_obstruction_min_s, self.door_obstruction_max_s)

        if block_dur is not None:
            self._activate_door_block(elev, t, dwell_actual + block_dur, manual=manual)
            elev.dwell_remaining_s = 0.0
            return

        t_close = t + dwell_actual + spec.door_close_s
        elev.door_token += 1
        self._push(
            t_close,
            DOOR_CLOSED,
            {"elevator_id": elev.spec.id, "token": elev.door_token, "floor": floor},
        )

    def _handle_obstruction_cleared(self, payload: dict[str, Any], t: float) -> None:
        elev = self.elevators[payload["elevator_id"]]
        if payload["token"] != elev.door_token:
            return
        floor = int(payload["floor"])
        elev.door_blocked = False
        elev.door_blocked_until = None
        elev.status = "CLOSING"
        rem = max(0.0, elev.dwell_remaining_s)
        elev.dwell_remaining_s = 0.0
        self._emit_trace("DOOR_CLEARED", t, elevator_id=elev.spec.id, floor=floor)
        self._sync_state(elev, t, "obstruction_cleared", force_door_status=True)
        elev.door_token += 1
        self._push(
            t + rem + elev.spec.door_close_s,
            DOOR_CLOSED,
            {"elevator_id": elev.spec.id, "token": elev.door_token, "floor": floor},
        )

    def _handle_door_closed(self, payload: dict[str, Any], t: float) -> None:
        elev = self.elevators[payload["elevator_id"]]
        if payload["token"] != elev.door_token:
            return
        floor = int(payload["floor"])
        elev.door_blocked = False
        elev.door_open_since = None
        elev.door_dwell_end_t = None
        elev.status = "IDLE" if (not elev.waiting and not elev.onboard) else "MOVING"
        self._emit_trace("DOOR_CLOSED", t, elevator_id=elev.spec.id, floor=floor, persons=elev.persons)

        # Smart Event-Driven ElevatorState Sync
        is_now_idle = not elev.waiting and not elev.onboard
        drift = (
            abs(t - elev.predicted_close_t)
            if elev.predicted_close_t is not None
            else 0.0
        )
        elev.predicted_close_t = None

        if is_now_idle:
            elev.direction = 0
            elev.target_floor = None
            elev.target_kind = None
            elev.mark_idle(t)
            self._sync_state(elev, t, "idle")
            if self.enable_idle_parking:
                self._schedule_parking(elev, t)
            return

        if drift > self.drift_threshold_s:
            self._sync_state(elev, t, "drift")

        self._dispatch_elevator(elev, t)

    def _handle_idle_parking(self, payload: dict[str, Any], t: float) -> None:
        elev = self.elevators[payload["elevator_id"]]
        if payload["token"] != elev.park_token:
            return
        if elev.status != "IDLE" or elev.waiting or elev.onboard:
            return
        target = self.allocator.get_parking_floor(elev.spec.id, t)
        if target is None:
            return
        if not elev.spec.serves(target):
            target = elev.spec.floors.nearest_valid_floor(target)
        if abs(target - elev.pos) > 1e-6:
            d = UP if target > elev.pos else DOWN
            self._start_move(elev, t, int(target), d, KIND_PARK)

    # ---- public stepping / running API --------------------------------
    def step(self) -> Optional[tuple[float, str]]:
        """Process the next event (batching simultaneous ``CALL_ARRIVAL``s at the same ``time_s``).

        Returns ``(time_s, event_type)`` or ``None`` when the event queue is empty.
        """
        if not self._heap:
            return None
        t, _seq, ev_type, payload = heapq.heappop(self._heap)
        if t > self.now:
            self.now = t
        self.total_events += 1

        if ev_type == CALL_ARRIVAL:
            batch = [payload["request"]]
            while self._heap and self._heap[0][0] <= t + EPS and self._heap[0][2] == CALL_ARRIVAL:
                _, _, _, p2 = heapq.heappop(self._heap)
                self.total_events += 1
                batch.append(p2["request"])
            self._handle_call_batch(batch, t)
        elif ev_type == ELEVATOR_ARRIVAL:
            self._handle_arrival(payload, t)
        elif ev_type == DOOR_OPENED:
            self._handle_door_opened(payload, t)
        elif ev_type == DOOR_OBSTRUCTION_CLEARED:
            self._handle_obstruction_cleared(payload, t)
        elif ev_type == DOOR_CLOSED:
            self._handle_door_closed(payload, t)
        elif ev_type == IDLE_PARKING_TRIGGER:
            self._handle_idle_parking(payload, t)
        else:
            raise ValueError("Unknown event type: %s" % ev_type)
        return (t, ev_type)

    def advance_to(self, target_time_s: float) -> int:
        """Process all scheduled events with ``time_s <= target_time_s`` and set clock."""
        processed = 0
        while self._heap and self._heap[0][0] <= target_time_s + EPS:
            self.step()
            processed += 1
        if target_time_s > self.now:
            self.now = target_time_s
        return processed

    def snapshot(self, t: Optional[float] = None) -> dict[str, Any]:
        """Real-time JSON-serializable state snapshot for Live WebSocket GUI."""
        cur = self.now if t is None else t
        dbg = self.allocator.debug_info()
        dedication = dbg.get("dedication") or {}
        waiting_by_floor: dict[str, list[dict[str, Any]]] = {}
        busy = 0
        for eid in self.elevator_order:
            ev = self.elevators[eid]
            if ev.waiting or ev.onboard or ev.status in ("MOVING", "OPENING", "OPEN", "BLOCKED", "CLOSING"):
                busy += 1
            for p in ev.waiting:
                key = str(p.src)
                waiting_by_floor.setdefault(key, []).append(
                    {"id": p.rid, "dst": p.dst, "elevator_id": eid, "wait_s": round(max(0.0, cur - p.t_orig), 1)}
                )
        m = len(self.elevator_order)
        live_rho = round(busy / float(m), 3) if m else 0.0
        metrics = compute_metrics(
            self.output_rows,
            self.requests,
            self.config,
            t_max_s=self.allocator.params.t_max_s,
            alloc_latencies_ms=self.alloc_latencies_ms,
            sync_counts=self.sync_counts,
        )
        return {
            "time_s": round(cur, 3),
            "done": not self._heap,
            "allocator": getattr(self.allocator, "name", "custom"),
            "routing_mode": self.routing_mode,
            "rho": live_rho,
            "gamma": round(float(dbg.get("gamma", 0.0)), 3),
            "hotspots": dbg.get("hotspots") or [],
            "dedication": dedication,
            "elevators": [
                self.elevators[eid].ui_snapshot(cur, dedicated_to=dedication.get(eid))
                for eid in self.elevator_order
            ],
            "waiting_by_floor": waiting_by_floor,
            "metrics": metrics,
            "sync_counts": dict(self.sync_counts),
            "recent_events": self.recent_events[-18:],
        }

    def run(
        self,
        output_csv_path: Optional[str] = None,
        trace_jsonl_path: Optional[str] = None,
        max_events: int = 500_000,
    ) -> SimulationResult:
        """Run until all scheduled events complete."""
        if trace_jsonl_path is not None:
            self.record_trace = True
        t_wall0 = time.perf_counter()
        steps = 0
        while self._heap:
            if steps >= max_events:
                raise RuntimeError("DESSimulator exceeded max_events=%d (possible livelock)" % max_events)
            self.step()
            steps += 1
        wall = time.perf_counter() - t_wall0

        if output_csv_path is not None:
            write_output_csv(output_csv_path, self.output_rows)
        if trace_jsonl_path is not None:
            write_trace_jsonl(trace_jsonl_path, self.config, self.trace)

        metrics = compute_metrics(
            self.output_rows,
            self.requests,
            self.config,
            t_max_s=self.allocator.params.t_max_s,
            alloc_latencies_ms=self.alloc_latencies_ms,
            sync_counts=self.sync_counts,
        )
        return SimulationResult(
            output_rows=self.output_rows,
            metrics=metrics,
            sync_counts=dict(self.sync_counts),
            retries=self.retries,
            total_events=self.total_events,
            trace=self.trace,
            alloc_latencies_ms=self.alloc_latencies_ms,
            wall_time_s=round(wall, 4),
        )


def write_trace_jsonl(path: str, config: SimulationConfig, trace: list[dict[str, Any]]) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps({"type": "META", "building": config.building.name, "seed": config.seed}) + "\n")
        for item in trace:
            fh.write(json.dumps(item) + "\n")


def read_trace_jsonl(source: str) -> list[dict[str, Any]]:
    import os

    if "\n" not in source and os.path.exists(source):
        with open(source, "r", encoding="utf-8-sig") as fh:
            lines = fh.readlines()
    else:
        lines = source.splitlines()
    return [json.loads(line) for line in lines if line.strip()]
