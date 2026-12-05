"""Elevator allocation algorithms (MicroPython-compatible).

Contents
--------
AlgoParams               tunable hyper-parameters (``algo_config.json``)
Pax                      passenger bookkeeping record
look_next_stop / serve_stop / look_stop_order
                         SCAN/LOOK car-control discipline shared *verbatim* by
                         the PC simulator (physical truth) and the allocator's
                         internal prediction model
InternalElevatorTracker  allocator-side model of one car (advance / plan / sync)
HotspotDetector          rolling-window traffic hotspot detection
ElevatorAllocator        common interface (init / allocate / on_elevator_state_update)
SmartElevatorAllocator   Score = dJ_passengers + gamma(rho)*dBusyTime + P_zone
FCFSAllocator            baseline: earliest-free car, strict arrival order
SCANAllocator            baseline: classic nearest-car / direction-aware heuristic
"""

import math

from shared.models import Response

UP = 1
DOWN = -1
EPS = 1e-9
BIG = 1e18

# tracker phases
PH_IDLE = 0      # at rest, doors closed, nothing to do
PH_REST = 1      # at rest, doors closed, about to decide
PH_MOVING = 2
PH_OPENING = 3   # doors opening (serve at open_t)
PH_STOPPED = 4   # doors open / closing until ready_t

KIND_TASK = 0
KIND_TURN = 1
KIND_PARK = 2


def base_request_id(rid):
    i = rid.find("_retry")
    return rid if i < 0 else rid[:i]


def _natural_key(rid):
    head = rid.rstrip("0123456789")
    tail = rid[len(head):]
    return (head, int(tail) if tail else -1, rid)


class AlgoParams(object):
    """Algorithm hyper-parameters.  Never stored in ``config.json``."""

    __slots__ = ("alpha", "beta", "t_max_s", "m_sla", "gamma_min", "gamma_max",
                 "hotspot_window_s", "hotspot_ratio", "hotspot_min_calls", "c_zone",
                 "avg_person_weight_kg", "idle_cooldown_s", "door_block_estimate_s",
                 "max_plan_stops")

    _DEFAULTS = (
        ("alpha", 1.5), ("beta", 0.1), ("t_max_s", 60.0), ("m_sla", 1000.0),
        ("gamma_min", 0.0), ("gamma_max", 2.0), ("hotspot_window_s", 60.0),
        ("hotspot_ratio", 0.4), ("hotspot_min_calls", 5), ("c_zone", 500.0),
        ("avg_person_weight_kg", 75.0), ("idle_cooldown_s", 4.0),
        ("door_block_estimate_s", 5.0), ("max_plan_stops", 400),
    )

    def __init__(self, **kw):
        for k, v in AlgoParams._DEFAULTS:
            setattr(self, k, kw.pop(k, v))
        if kw:
            raise ValueError("unknown AlgoParams: %s" % (sorted(kw.keys()),))
        if self.c_zone >= self.m_sla:
            raise ValueError("c_zone must be < m_sla so SLA rescue can override dedication")

    @classmethod
    def from_dict(cls, d):
        return cls(**dict(d))

    def to_dict(self):
        out = {}
        for k, _ in AlgoParams._DEFAULTS:
            out[k] = getattr(self, k)
        return out


class Pax(object):
    """One passenger as seen by a car controller / tracker."""

    __slots__ = ("rid", "t_req", "t_orig", "src", "dst", "dir", "weight", "t_direct",
                 "t_pickup", "t_drop")

    def __init__(self, rid, t_req, src, dst, weight=75.0, t_orig=None, t_direct=0.0):
        self.rid = rid
        self.t_req = t_req
        self.t_orig = t_req if t_orig is None else t_orig
        self.src = src
        self.dst = dst
        self.dir = UP if dst > src else DOWN
        self.weight = weight
        self.t_direct = t_direct
        self.t_pickup = None
        self.t_drop = None


def _pax_order(p):
    return (p.t_orig, p.t_req, _natural_key(p.rid))


def can_board(spec, persons, load, weight):
    """Capacity rule shared by simulator and allocator (an empty car always
    accepts one passenger so nobody can be stranded by the weight limit)."""
    if persons >= spec.max_persons:
        return False
    if persons > 0 and load + weight > spec.max_weight_kg + 1e-9:
        return False
    return True


# ---------------------------------------------------------------------------
# SCAN / LOOK discipline (shared by simulator & allocator)
# ---------------------------------------------------------------------------
def look_next_stop(spec, pos, vel, d, waiting, onboard, full, park=None):
    """Choose the next stop for a car.

    Returns ``(floor, travel_dir, kind)`` or ``None`` when there is nothing to do.
    ``kind`` is KIND_TASK (doors open), KIND_TURN (stop without doors, needed to
    reverse a moving car) or KIND_PARK (idle repositioning, no doors).
    Pickups are ignored while the car is full (full-car bypass).
    """
    motion = spec.motion
    speed = vel if vel >= 0 else -vel
    moving = speed > 1e-7
    if moving:
        d = UP if vel > 0 else DOWN
        stop_d = motion.stopping_distance(speed)
    else:
        stop_d = 0.0

    has_tasks = bool(onboard) or (bool(waiting) and not (full and onboard))
    if not has_tasks:
        if park is not None and not (moving and (park - pos) * d < stop_d - 1e-7):
            return (park, UP if park > pos else DOWN, KIND_PARK)
        if moving:
            f = spec.floors.first_at_or_beyond(pos + d * stop_d, d)
            if f is None:
                f = spec.floors.nearest_valid_floor(pos + d * stop_d)
            return (f, d, KIND_TURN)
        return None

    skip_pickups = full and bool(onboard)

    if d == 0 and not moving:
        best = None
        best_key = None
        for p in onboard:
            k = (abs(p.dst - pos), p.dst)
            if best_key is None or k < best_key:
                best_key, best = k, p.dst
        if not skip_pickups:
            for p in waiting:
                k = (abs(p.src - pos), p.src)
                if best_key is None or k < best_key:
                    best_key, best = k, p.src
        if abs(best - pos) < 1e-7:
            return (best, 0, KIND_TASK)
        return (best, UP if best > pos else DOWN, KIND_TASK)

    for attempt in (0, 1):
        # A: nearest reachable stop in direction d (drop-offs or same-direction pickups)
        best = None
        best_dist = BIG
        far_b = None
        far_dist = -1.0
        for p in onboard:
            dist = (p.dst - pos) * d
            if dist >= stop_d - 1e-7 and dist < best_dist:
                best_dist, best = dist, p.dst
        if not skip_pickups:
            for p in waiting:
                dist = (p.src - pos) * d
                if dist < stop_d - 1e-7:
                    continue
                if p.dir == d:
                    if dist < best_dist:
                        best_dist, best = dist, p.src
                elif dist > far_dist:
                    far_dist, far_b = dist, p.src
        if best is not None:
            return (best, d, KIND_TASK)
        # B: turnaround at the farthest opposite-direction pickup
        if far_b is not None:
            return (far_b, d, KIND_TASK)
        if moving:
            f = spec.floors.first_at_or_beyond(pos + d * stop_d, d)
            if f is None:
                f = spec.floors.nearest_valid_floor(pos + d * stop_d)
            return (f, d, KIND_TURN)
        d = -d  # reverse (LOOK)
    return None


def serve_stop(spec, floor, arrive_dir, waiting, onboard, persons, load):
    """Doors have finished opening at ``floor``.

    Returns ``(alight, board, denied, new_dir, persons, load)``.  ``denied`` are
    passengers whose direction matched but who could not board (car full).
    """
    alight = [p for p in onboard if p.dst == floor]
    for p in alight:
        persons -= 1
        load -= p.weight
    if persons < 0:
        persons = 0
    if load < 0:
        load = 0.0
    at_floor = [p for p in waiting if p.src == floor]
    at_floor.sort(key=_pax_order)
    d = arrive_dir
    if d == 0 and at_floor:
        d = at_floor[0].dir
    board = []
    denied = []
    taken = {}

    def try_board(dirn, persons, load):
        for p in at_floor:
            if p.dir != dirn or p.rid in taken:
                continue
            if can_board(spec, persons, load, p.weight):
                board.append(p)
                persons += 1
                load += p.weight
            else:
                denied.append(p)
            taken[p.rid] = True
        return persons, load

    if d != 0:
        persons, load = try_board(d, persons, load)
    remaining_on = [p for p in onboard if p.dst != floor] + board
    rest_wait = [p for p in waiting if p.rid not in taken]
    ahead = False
    if d != 0:
        for p in remaining_on:
            if (p.dst - floor) * d > 0:
                ahead = True
                break
        if not ahead:
            for p in rest_wait:
                if (p.src - floor) * d > 0:
                    ahead = True
                    break
    if not ahead:
        if d != 0:
            d = -d
            persons, load = try_board(d, persons, load)
            remaining_on = [p for p in onboard if p.dst != floor] + board
            rest_wait = [p for p in waiting if p.rid not in taken]
        if not remaining_on and not rest_wait:
            d = 0
    return alight, board, denied, d, persons, load


def is_full(spec, persons, load, avg_w):
    return not can_board(spec, persons, load, avg_w)


def look_stop_order(spec, pos, vel, d, waiting, onboard, persons, load, avg_w, limit=200):
    """Ordered list of door-opening stops the car will make (ElevatorState.queue)."""
    waiting = list(waiting)
    onboard = list(onboard)
    out = []
    n = 0
    while (waiting or onboard) and n < limit:
        n += 1
        nxt = look_next_stop(spec, pos, vel, d, waiting, onboard, is_full(spec, persons, load, avg_w))
        if nxt is None:
            break
        f, td, kind = nxt
        pos, vel = float(f), 0.0
        if kind != KIND_TASK:
            d = td
            continue
        alight, board, denied, d, persons, load = serve_stop(spec, f, td, waiting, onboard, persons, load)
        if not out or out[-1] != f:
            out.append(f)
        gone = {}
        for p in alight:
            gone[p.rid] = True
        onboard = [p for p in onboard if p.rid not in gone] + board
        bset = {}
        for p in board:
            bset[p.rid] = True
        waiting = [p for p in waiting if p.rid not in bset]
        if denied and not board and not alight:
            # the car cannot make progress here -> avoid an endless loop
            dset = {}
            for p in denied:
                dset[p.rid] = True
            waiting = [p for p in waiting if p.rid not in dset]
    return out


# ---------------------------------------------------------------------------
# Internal elevator tracker (allocator-side prediction)
# ---------------------------------------------------------------------------
class _SimState(object):
    __slots__ = ("pos", "vel", "d", "t", "phase", "open_t", "ready_t", "arr_dir",
                 "waiting", "onboard", "persons", "load", "park", "stops", "max_persons_seen")

    def copy(self):
        s = _SimState()
        s.pos = self.pos
        s.vel = self.vel
        s.d = self.d
        s.t = self.t
        s.phase = self.phase
        s.open_t = self.open_t
        s.ready_t = self.ready_t
        s.arr_dir = self.arr_dir
        s.waiting = list(self.waiting)
        s.onboard = list(self.onboard)
        s.persons = self.persons
        s.load = self.load
        s.park = self.park
        s.stops = 0
        s.max_persons_seen = self.persons
        return s


class PlanResult(object):
    __slots__ = ("pickup", "drop", "busy_until", "stops", "complete", "max_persons_seen")

    def __init__(self):
        self.pickup = {}
        self.drop = {}
        self.busy_until = 0.0
        self.stops = 0
        self.complete = True
        self.max_persons_seen = 0


class InternalElevatorTracker(object):
    """Allocator-side model of one car.

    * ``advance(t)``  replays predicted motion/stops up to ``t``
    * ``plan(extra)`` predicts the full remaining SCAN/LOOK route (optionally
      with an extra passenger inserted) without mutating the tracker
    * ``sync(state)`` re-anchors the model on an ``ElevatorState`` message
    """

    __slots__ = ("spec", "params", "s", "dedicated_to")

    def __init__(self, spec, params):
        self.spec = spec
        self.params = params
        s = _SimState()
        s.pos = float(spec.initial_floor)
        s.vel = 0.0
        s.d = 0
        s.t = 0.0
        s.phase = PH_IDLE
        s.open_t = 0.0
        s.ready_t = 0.0
        s.arr_dir = 0
        s.waiting = []
        s.onboard = []
        s.persons = 0
        s.load = 0.0
        s.park = None
        s.stops = 0
        s.max_persons_seen = 0
        self.s = s
        self.dedicated_to = None

    # ---- properties -------------------------------------------------
    @property
    def pos(self):
        return self.s.pos

    @property
    def direction(self):
        return self.s.d

    def is_idle(self):
        return not self.s.waiting and not self.s.onboard

    def all_pax(self):
        return self.s.waiting + self.s.onboard

    def find(self, rid):
        for p in self.s.waiting:
            if p.rid == rid:
                return p
        for p in self.s.onboard:
            if p.rid == rid:
                return p
        return None

    def remove(self, rid):
        s = self.s
        n = len(s.waiting)
        s.waiting = [p for p in s.waiting if p.rid != rid]
        if len(s.waiting) != n:
            return True
        for p in s.onboard:
            if p.rid == rid:
                s.onboard = [q for q in s.onboard if q.rid != rid]
                s.persons = max(0, s.persons - 1)
                s.load = max(0.0, s.load - p.weight)
                return True
        return False

    def add(self, pax):
        self.s.waiting.append(pax)
        self.s.park = None
        if self.s.phase == PH_IDLE:
            self.s.phase = PH_REST

    # ---- core replay --------------------------------------------------
    def _run(self, st, until, record_pickup, record_drop):
        spec = self.spec
        motion = spec.motion
        avg_w = self.params.avg_person_weight_kg
        guard = 0
        limit = self.params.max_plan_stops
        while guard < limit:
            guard += 1
            if st.phase == PH_OPENING:
                if st.open_t > until:
                    return True
                f = int(round(st.pos))
                alight, board, denied, nd, st.persons, st.load = serve_stop(
                    spec, f, st.arr_dir, st.waiting, st.onboard, st.persons, st.load)
                gone = {}
                for p in alight:
                    gone[p.rid] = True
                    record_drop(p, st.open_t)
                for p in board:
                    record_pickup(p, st.open_t)
                st.onboard = [p for p in st.onboard if p.rid not in gone] + board
                bset = {}
                for p in board:
                    bset[p.rid] = True
                st.waiting = [p for p in st.waiting if p.rid not in bset]
                if st.persons > st.max_persons_seen:
                    st.max_persons_seen = st.persons
                st.ready_t = st.open_t + spec.stop_time_estimate(len(board), len(alight)) - spec.door_open_s
                st.d = nd
                st.phase = PH_STOPPED
                st.stops += 1
                continue
            if st.phase == PH_STOPPED:
                if st.ready_t > until:
                    return True
                st.t = st.ready_t
                st.phase = PH_REST
            if st.phase == PH_IDLE and not st.waiting and not st.onboard and st.park is None:
                if until > st.t and until < BIG:
                    st.t = until
                return True
            full = is_full(spec, st.persons, st.load, avg_w)
            nxt = look_next_stop(spec, st.pos, st.vel, st.d, st.waiting, st.onboard, full, st.park)
            if nxt is None:
                st.phase = PH_IDLE
                st.d = 0
                st.vel = 0.0
                if until > st.t and until < BIG:
                    st.t = until
                return True
            f, td, kind = nxt
            seg = motion.plan(st.pos, st.vel, f)
            t_arr = st.t + seg.duration
            if t_arr > until:
                dt = until - st.t
                st.pos = seg.position(dt)
                st.vel = seg.velocity(dt)
                st.t = until
                st.phase = PH_MOVING
                st.d = td if td != 0 else st.d
                return True
            st.pos = float(f)
            st.vel = 0.0
            st.t = t_arr
            if kind == KIND_PARK:
                st.park = None
                st.phase = PH_IDLE
                st.d = 0
                continue
            if kind == KIND_TURN:
                st.phase = PH_REST
                st.d = td
                continue
            st.arr_dir = td
            st.open_t = t_arr + spec.door_open_s
            st.phase = PH_OPENING
        return False  # guard hit (should not happen)

    def advance(self, t):
        st = self.s
        if t <= st.t and st.phase not in (PH_OPENING, PH_STOPPED):
            return

        def rec_pick(p, tt):
            p.t_pickup = tt

        def rec_drop(p, tt):
            p.t_drop = tt

        self._run(st, t, rec_pick, rec_drop)
        if st.t < t:
            st.t = t

    def plan(self, extra=None, now=None):
        st = self.s.copy()
        st.park = None
        if extra is not None:
            st.waiting.append(extra)
            if st.phase == PH_IDLE:
                st.phase = PH_REST
        if st.phase == PH_IDLE:
            st.phase = PH_REST
        res = PlanResult()
        pick = res.pickup
        drop = res.drop

        def rec_pick(p, tt):
            pick[p.rid] = tt

        def rec_drop(p, tt):
            drop[p.rid] = tt

        res.complete = self._run(st, BIG, rec_pick, rec_drop) and not st.waiting and not st.onboard
        busy = st.t if st.phase != PH_STOPPED else st.ready_t
        if now is not None and busy < now:
            busy = now
        res.busy_until = busy
        res.stops = st.stops
        res.max_persons_seen = st.max_persons_seen
        return res

    # ---- synchronisation -------------------------------------------
    def sync(self, state):
        self.advance(state.time_s)
        st = self.s
        q = {}
        for f in state.queue:
            q[f] = True
        new_wait = []
        new_on = []
        for p in st.waiting:
            if p.src in q:
                new_wait.append(p)
            elif p.dst in q:
                if p.t_pickup is None:
                    p.t_pickup = state.time_s
                new_on.append(p)
        for p in st.onboard:
            if p.dst in q:
                new_on.append(p)
        st.waiting = new_wait
        st.onboard = new_on
        st.pos = float(state.floor)
        st.vel = 0.0
        st.t = state.time_s
        ds = state.door_status
        if ds == "blocked":
            st.phase = PH_STOPPED
            st.ready_t = state.time_s + self.spec.door_close_s + self.params.door_block_estimate_s
        elif ds == "open":
            st.phase = PH_STOPPED
            st.ready_t = state.time_s + self.spec.door_close_s
        else:
            st.phase = PH_REST if (new_wait or new_on) else PH_IDLE
            st.ready_t = state.time_s
        st.persons = state.persons if state.persons is not None else len(new_on)
        if state.load_kg is not None:
            st.load = state.load_kg
        else:
            st.load = 0.0
            for p in new_on:
                st.load += p.weight
        if state.queue:
            first = state.queue[0]
            if first != state.floor:
                st.d = UP if first > state.floor else DOWN
        else:
            st.d = 0
        st.park = None


# ---------------------------------------------------------------------------
# Hotspot detection
# ---------------------------------------------------------------------------
class HotspotDetector(object):
    """Rolling-window call statistics (both ``src`` and ``dst`` are counted)."""

    __slots__ = ("window_s", "ratio", "min_calls", "_events")

    def __init__(self, window_s=60.0, ratio=0.4, min_calls=5):
        self.window_s = window_s
        self.ratio = ratio
        self.min_calls = min_calls
        self._events = []

    def record(self, t, src, dst):
        self._events.append((t, src, dst))
        self.prune(t)

    def prune(self, t):
        cut = t - self.window_s
        i = 0
        ev = self._events
        while i < len(ev) and ev[i][0] < cut:
            i += 1
        if i:
            self._events = ev[i:]

    def hotspots(self):
        """``[(floor, count, share), ...]`` sorted by count (desc)."""
        n = len(self._events)
        if n == 0:
            return []
        counts = {}
        for _, s, d in self._events:
            counts[s] = counts.get(s, 0) + 1
            if d != s:
                counts[d] = counts.get(d, 0) + 1
        out = []
        for f, c in counts.items():
            share = c / float(n)
            if share > self.ratio and c >= self.min_calls:
                out.append((f, c, share))
        out.sort(key=lambda x: (-x[1], x[0]))
        return out

    def calls_in_window(self):
        return len(self._events)


# ---------------------------------------------------------------------------
# Allocator interface
# ---------------------------------------------------------------------------
class ElevatorAllocator(object):
    """Common interface between any simulator and any allocation brain."""

    __slots__ = ("params", "config", "_orig_time")

    name = "base"

    def __init__(self, params=None):
        self.params = params if params is not None else AlgoParams()
        self.config = None
        self._orig_time = {}

    def init(self, config):
        self.config = config
        self._orig_time = {}

    def allocate(self, request):
        raise NotImplementedError()

    def on_elevator_state_update(self, state):
        pass

    def get_parking_floor(self, elevator_id, time_s):
        return None

    def order_requests(self, requests, now):
        """Order simultaneous requests: aging priority 1 + beta * (now - t_orig)."""
        beta = self.params.beta

        def key(r):
            t0 = self._orig_time.get(base_request_id(r.request_id), r.time_s)
            return (-(1.0 + beta * (now - t0)), r.time_s, _natural_key(r.request_id))

        return sorted(requests, key=key)

    def debug_info(self):
        return {}

    def _feasible(self, request):
        out = []
        for e in self.config.building.elevators:
            if e.serves_pair(request.src, request.dst):
                out.append(e)
        if not out:
            raise ValueError("Rule 6 violated: no elevator serves %d->%d" % (request.src, request.dst))
        return out

    def _remember(self, request):
        base = base_request_id(request.request_id)
        if base not in self._orig_time:
            self._orig_time[base] = request.time_s
        return self._orig_time[base]


# ---------------------------------------------------------------------------
# Smart allocator
# ---------------------------------------------------------------------------
class SmartElevatorAllocator(ElevatorAllocator):
    """Strict-online destination dispatch.

    Score(e, r) = dJ_passengers + gamma(rho) * dBusyTime + P_zone
    """

    __slots__ = ("trackers", "order", "hotspots", "dedication", "last_scores",
                 "last_rho", "_t_direct_cache")

    name = "smart"

    def __init__(self, params=None):
        ElevatorAllocator.__init__(self, params)
        self.trackers = {}
        self.order = []
        self.hotspots = None
        self.dedication = {}
        self.last_scores = {}
        self.last_rho = 0.0
        self._t_direct_cache = {}

    def init(self, config):
        ElevatorAllocator.init(self, config)
        p = self.params
        self.trackers = {}
        self.order = []
        for e in config.building.elevators:
            self.trackers[e.id] = InternalElevatorTracker(e, p)
            self.order.append(e.id)
        self.hotspots = HotspotDetector(p.hotspot_window_s, p.hotspot_ratio, p.hotspot_min_calls)
        self.dedication = {}
        self.last_scores = {}
        self.last_rho = 0.0
        self._t_direct_cache = {}

    # ---- helpers -----------------------------------------------------
    def _t_direct(self, src, dst, feasible):
        key = (src, dst)
        v = self._t_direct_cache.get(key)
        if v is None:
            d = abs(dst - src)
            v = BIG
            for e in feasible:
                tt = e.motion.travel_time(d)
                if tt < v:
                    v = tt
            self._t_direct_cache[key] = v
        return v

    def _j(self, t_orig, t_pick, t_drop, t_direct):
        p = self.params
        w = t_drop - t_orig
        dex = w - t_direct
        if dex < 0:
            dex = 0.0
        wait = t_pick - t_orig
        sla = wait - p.t_max_s
        if sla < 0:
            sla = 0.0
        return math.pow(dex, p.alpha) + p.m_sla * sla

    def _plan_cost(self, tracker, plan, extra=None):
        total = 0.0
        pax = tracker.all_pax()
        if extra is not None:
            pax = pax + [extra]
        for x in pax:
            t_drop = plan.drop.get(x.rid)
            if t_drop is None:
                t_drop = x.t_drop
            t_pick = x.t_pickup if x.t_pickup is not None else plan.pickup.get(x.rid)
            if t_drop is None or t_pick is None:
                total += 1e9  # could not be served in the plan horizon
                continue
            total += self._j(x.t_orig, t_pick, t_drop, x.t_direct)
        return total

    def rho(self):
        m = len(self.order)
        if m == 0:
            return 0.0
        busy = 0
        for eid in self.order:
            if not self.trackers[eid].is_idle():
                busy += 1
        return busy / float(m)

    def gamma(self, rho):
        p = self.params
        return p.gamma_min + (p.gamma_max - p.gamma_min) * rho

    # ---- hotspot soft dedication ------------------------------------
    def _update_dedication(self):
        specs = self.config.building.elevators
        m = len(specs)
        prev = self.dedication
        self.dedication = {}
        for eid in self.order:
            self.trackers[eid].dedicated_to = None
        if m <= 1:
            return
        hs = self.hotspots.hotspots()
        if not hs:
            return
        budget = m - 1
        for f_hot, count, share in hs:
            if budget <= 0:
                break
            want = int(share * m)
            if want < 1:
                want = 1
            if want > budget:
                want = budget
            cands = [e for e in specs if e.serves(f_hot) and e.id not in self.dedication]
            cands.sort(key=lambda e: (0 if prev.get(e.id) == f_hot else 1,
                                      abs(self.trackers[e.id].pos - f_hot), e.id))
            got = 0
            for e in cands:
                if got >= want:
                    break
                if self._dedication_safe(e, specs):
                    self.dedication[e.id] = f_hot
                    self.trackers[e.id].dedicated_to = f_hot
                    got += 1
                    budget -= 1
        return

    def _dedication_safe(self, cand, specs):
        """Never leave a floor served by ``cand`` without a non-dedicated car."""
        for f in cand.floors.all_floors():
            ok = False
            for e in specs:
                if e.id == cand.id or e.id in self.dedication:
                    continue
                if e.serves(f):
                    ok = True
                    break
            if not ok:
                return False
        return True

    def _p_zone(self, e, request, feasible):
        f_hot = self.dedication.get(e.id)
        if f_hot is None:
            return 0.0
        if request.src == f_hot or request.dst == f_hot:
            return 0.0
        for o in feasible:
            if o.id != e.id and o.id not in self.dedication:
                return self.params.c_zone
        return 0.0

    # ---- main entry --------------------------------------------------
    def allocate(self, request):
        t = request.time_s
        p = self.params
        # 1. advance internal trackers
        for eid in self.order:
            self.trackers[eid].advance(t)
        # retries: forget the superseded passenger record
        t_orig = self._remember(request)
        base = base_request_id(request.request_id)
        if base != request.request_id:
            for eid in self.order:
                tr = self.trackers[eid]
                for x in tr.all_pax():
                    if base_request_id(x.rid) == base:
                        tr.remove(x.rid)
        # 2. hotspots
        self.hotspots.record(t, request.src, request.dst)
        self._update_dedication()
        # 3. feasibility
        feasible = self._feasible(request)
        t_direct = self._t_direct(request.src, request.dst, feasible)
        # 4./5. route insertion + unified cost
        rho = self.rho()
        self.last_rho = rho
        g = self.gamma(rho)
        best = None
        best_key = None
        scores = {}
        for e in feasible:
            tr = self.trackers[e.id]
            pax = Pax(request.request_id, t, request.src, request.dst,
                      p.avg_person_weight_kg, t_orig, t_direct)
            before = tr.plan(None, t)
            after = tr.plan(pax, t)
            dj = self._plan_cost(tr, after, pax) - self._plan_cost(tr, before)
            dbusy = after.busy_until - before.busy_until
            pz = self._p_zone(e, request, feasible)
            score = dj + g * dbusy + pz
            scores[e.id] = (score, dj, dbusy, pz)
            key = (score, dbusy, e.id)
            if best_key is None or key < best_key:
                best_key, best = key, e
        self.last_scores = scores
        pax = Pax(request.request_id, t, request.src, request.dst,
                  p.avg_person_weight_kg, t_orig, t_direct)
        self.trackers[best.id].add(pax)
        return Response(request.request_id, best.id)

    def on_elevator_state_update(self, state):
        tr = self.trackers.get(state.elevator_id)
        if tr is not None:
            tr.sync(state)

    # ---- idle parking --------------------------------------------------
    def get_parking_floor(self, elevator_id, time_s):
        tr = self.trackers.get(elevator_id)
        if tr is None:
            return None
        for eid in self.order:
            self.trackers[eid].advance(time_s)
        if not tr.is_idle():
            return None
        self.hotspots.prune(time_s)
        self._update_dedication()
        spec = tr.spec
        f_hot = self.dedication.get(elevator_id)
        if f_hot is not None:
            target = spec.floors.nearest_valid_floor(f_hot)
        else:
            target = self._general_parking(elevator_id)
        if target is None:
            return None
        if abs(target - tr.pos) > 1e-6:
            tr.s.park = target
            if tr.s.phase == PH_IDLE:
                tr.s.phase = PH_REST
        return target

    def _general_parking(self, elevator_id):
        b = self.config.building
        general = [eid for eid in self.order if eid not in self.dedication]
        mg = len(general)
        if mg == 0:
            return None
        fmin = b.floors.min_floor
        fmax = b.floors.max_floor
        slots = []
        for k in range(1, mg + 1):
            slots.append(int(round(fmin + (2.0 * k - 1.0) / (2.0 * mg) * (fmax - fmin))))
        # busy general cars "cover" the slot nearest to them
        idle = []
        for eid in general:
            tr = self.trackers[eid]
            if tr.is_idle():
                idle.append(eid)
            elif slots:
                j = min(range(len(slots)), key=lambda i: (abs(slots[i] - tr.pos), i))
                slots.pop(j)
        # greedy proximity matching of idle cars to remaining slots
        assign = {}
        idle = list(idle)
        while idle and slots:
            best = None
            for eid in idle:
                tr = self.trackers[eid]
                for i in range(len(slots)):
                    snapped = tr.spec.floors.nearest_valid_floor(slots[i])
                    key = (abs(snapped - tr.pos), eid, i)
                    if best is None or key < best[0]:
                        best = (key, eid, i, snapped)
            _, eid, i, snapped = best
            assign[eid] = snapped
            idle.remove(eid)
            slots.pop(i)
        if elevator_id in assign:
            return assign[elevator_id]
        tr = self.trackers[elevator_id]
        return tr.spec.floors.nearest_valid_floor(tr.pos)

    def debug_info(self):
        hs = self.hotspots.hotspots() if self.hotspots else []
        return {
            "rho": self.last_rho,
            "gamma": self.gamma(self.last_rho),
            "hotspots": [[f, c, round(s, 3)] for f, c, s in hs],
            "dedication": dict(self.dedication),
            "last_scores": dict((k, [round(x, 3) for x in v]) for k, v in self.last_scores.items()),
        }


# ---------------------------------------------------------------------------
# Baselines
# ---------------------------------------------------------------------------
class FCFSAllocator(ElevatorAllocator):
    """Earliest-free / least-loaded feasible car, calls served in arrival order."""

    __slots__ = ("free_at", "last_floor", "count")

    name = "fcfs"

    def __init__(self, params=None):
        ElevatorAllocator.__init__(self, params)
        self.free_at = {}
        self.last_floor = {}
        self.count = {}

    def init(self, config):
        ElevatorAllocator.init(self, config)
        self.free_at = {}
        self.last_floor = {}
        self.count = {}
        for e in config.building.elevators:
            self.free_at[e.id] = 0.0
            self.last_floor[e.id] = e.initial_floor
            self.count[e.id] = 0

    def allocate(self, request):
        self._remember(request)
        best = None
        best_key = None
        for e in self._feasible(request):
            start = max(self.free_at[e.id], request.time_s)
            key = (start, self.count[e.id], e.id)
            if best_key is None or key < best_key:
                best_key, best = key, e
        e = best
        start = max(self.free_at[e.id], request.time_s)
        m = e.motion
        done = (start + m.travel_time(abs(request.src - self.last_floor[e.id]))
                + e.stop_time_estimate(1, 0) + m.travel_time(abs(request.dst - request.src))
                + e.stop_time_estimate(0, 1))
        self.free_at[e.id] = done
        self.last_floor[e.id] = request.dst
        self.count[e.id] += 1
        return Response(request.request_id, e.id)

    def on_elevator_state_update(self, state):
        if state.elevator_id in self.free_at and not state.queue:
            self.free_at[state.elevator_id] = state.time_s
            self.last_floor[state.elevator_id] = state.floor


class SCANAllocator(ElevatorAllocator):
    """Classic nearest-car / direction-aware SCAN heuristic (figure of
    suitability in floors), no fairness, load cost, capacity or hotspots."""

    __slots__ = ("trackers",)

    name = "scan"

    def __init__(self, params=None):
        ElevatorAllocator.__init__(self, params)
        self.trackers = {}

    def init(self, config):
        ElevatorAllocator.init(self, config)
        self.trackers = {}
        for e in config.building.elevators:
            self.trackers[e.id] = InternalElevatorTracker(e, self.params)

    def _cost(self, tr, src, pdir):
        pos = tr.pos
        d = tr.direction
        if tr.is_idle() or d == 0:
            return abs(src - pos)
        floors = [x.dst for x in tr.s.onboard] + [x.src for x in tr.s.waiting] + [pos]
        far_d = max(floors) if d == UP else min(floors)
        far_o = min(floors) if d == UP else max(floors)
        ahead = (src - pos) * d >= 0
        if pdir == d and ahead:
            return abs(src - pos)
        if pdir != d:
            return abs(far_d - pos) + abs(far_d - src)
        return abs(far_d - pos) + abs(far_d - far_o) + abs(far_o - src)

    def allocate(self, request):
        self._remember(request)
        t = request.time_s
        for tr in self.trackers.values():
            tr.advance(t)
        pdir = request.direction()
        best = None
        best_key = None
        for e in self._feasible(request):
            tr = self.trackers[e.id]
            key = (self._cost(tr, request.src, pdir), e.id)
            if best_key is None or key < best_key:
                best_key, best = key, e
        self.trackers[best.id].add(Pax(request.request_id, t, request.src, request.dst,
                                       self.params.avg_person_weight_kg))
        return Response(request.request_id, best.id)

    def on_elevator_state_update(self, state):
        tr = self.trackers.get(state.elevator_id)
        if tr is not None:
            tr.sync(state)


ALLOCATORS = {
    "smart": SmartElevatorAllocator,
    "fcfs": FCFSAllocator,
    "scan": SCANAllocator,
}


def make_allocator(name, params=None):
    cls = ALLOCATORS.get(name.lower())
    if cls is None:
        raise ValueError("unknown allocator '%s'" % name)
    return cls(params)
