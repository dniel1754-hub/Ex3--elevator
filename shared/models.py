"""Contract data model (MicroPython-compatible).

Classes mirror ``docs/CONTRACT.md``:
  FloorSet, ElevatorSpec, BuildingConfig, SimulationConfig,
  Request, Response, ElevatorState

This module does *not* validate against the JSON schema (that lives in
``pc/config_loader.py``); it only converts between dicts and objects so the
same code can run on the ESP32.
"""

import math

from shared.physics import KinematicMotionModel, SimpleLinearMotionModel, motion_from_dict

UP = 1
DOWN = -1
IDLE = 0


def _is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


class FloorSet(object):
    """Set of served floors stored as a single offset boolean array.

    ``idx = floor - min_floor``; negative basements and non-contiguous
    express floor lists are handled by the same array, with O(1) lookup.
    """

    __slots__ = ("min_floor", "max_floor", "_served", "_count", "_is_range")

    def __init__(self, floors):
        floors = [int(f) for f in floors]
        if not floors:
            raise ValueError("FloorSet must not be empty")
        lo = min(floors)
        hi = max(floors)
        self.min_floor = lo
        self.max_floor = hi
        served = [False] * (hi - lo + 1)
        for f in floors:
            served[f - lo] = True
        self._served = served
        self._count = 0
        for b in served:
            if b:
                self._count += 1
        self._is_range = False

    @classmethod
    def from_range(cls, lo, hi):
        if hi < lo:
            raise ValueError("range max < min")
        fs = cls([lo, hi])
        for i in range(len(fs._served)):
            fs._served[i] = True
        fs._count = hi - lo + 1
        fs._is_range = True
        return fs

    @classmethod
    def from_json(cls, obj):
        """Accept contract ``Floors``: ``{"min": a, "max": b}`` or ``[f, ...]``."""
        if isinstance(obj, FloorSet):
            return obj
        if isinstance(obj, dict):
            return cls.from_range(int(obj["min"]), int(obj["max"]))
        return cls(obj)

    # --- queries -----------------------------------------------------
    def contains(self, floor):
        if not _is_int(floor):
            if isinstance(floor, float) and floor == int(floor):
                floor = int(floor)
            else:
                return False
        idx = floor - self.min_floor
        if idx < 0 or idx >= len(self._served):
            return False
        return self._served[idx]

    def __contains__(self, floor):
        return self.contains(floor)

    def __len__(self):
        return self._count

    def __iter__(self):
        return iter(self.all_floors())

    def all_floors(self):
        lo = self.min_floor
        return [lo + i for i, b in enumerate(self._served) if b]

    def is_range(self):
        return self._is_range or self._count == len(self._served)

    def nearest_valid_floor(self, target):
        """Closest served floor to ``target`` (ties resolved toward the lower floor)."""
        t = int(round(target))
        if t <= self.min_floor:
            return self.min_floor
        if t >= self.max_floor:
            return self.max_floor
        if self.contains(t):
            return t
        span = len(self._served)
        for k in range(1, span + 1):
            lo = t - k
            if lo >= self.min_floor and self._served[lo - self.min_floor]:
                return lo
            hi = t + k
            if hi <= self.max_floor and self._served[hi - self.min_floor]:
                return hi
        return self.min_floor

    def first_at_or_beyond(self, pos, direction):
        """First served floor ``f`` with ``(f - pos) * direction >= 0``; None if none."""
        if direction >= 0:
            f = max(int(math.ceil(pos - 1e-7)), self.min_floor)
            while f <= self.max_floor:
                if self._served[f - self.min_floor]:
                    return f
                f += 1
        else:
            f = min(int(math.floor(pos + 1e-7)), self.max_floor)
            while f >= self.min_floor:
                if self._served[f - self.min_floor]:
                    return f
                f -= 1
        return None

    def is_subset_of(self, other):
        for f in self.all_floors():
            if not other.contains(f):
                return False
        return True

    def to_json(self):
        if self._is_range:
            return {"min": self.min_floor, "max": self.max_floor}
        return self.all_floors()

    def __eq__(self, other):
        return isinstance(other, FloorSet) and self.all_floors() == other.all_floors()

    def __repr__(self):
        if self.is_range():
            return "FloorSet(%d..%d)" % (self.min_floor, self.max_floor)
        return "FloorSet(%s)" % (self.all_floors(),)


class ElevatorSpec(object):
    """Static description of one elevator car (contract ``Elevator``)."""

    __slots__ = ("id", "floors", "initial_floor", "max_weight_kg", "max_persons",
                 "door_open_s", "door_close_s", "max_speed_floors_per_s",
                 "acceleration_floors_per_s2", "boarding_mean_s", "boarding_std_s",
                 "boarding_min_s", "fixed_dwell_s", "motion")

    def __init__(self, id, floors, initial_floor, max_weight_kg, max_persons,
                 door_open_s, door_close_s, max_speed_floors_per_s,
                 acceleration_floors_per_s2, boarding_mean_s, boarding_std_s,
                 boarding_min_s, fixed_dwell_s=0.0, motion=None):
        self.id = str(id)
        self.floors = FloorSet.from_json(floors)
        self.initial_floor = int(initial_floor)
        self.max_weight_kg = float(max_weight_kg)
        self.max_persons = int(max_persons)
        self.door_open_s = float(door_open_s)
        self.door_close_s = float(door_close_s)
        self.max_speed_floors_per_s = float(max_speed_floors_per_s)
        self.acceleration_floors_per_s2 = (None if acceleration_floors_per_s2 is None
                                           else float(acceleration_floors_per_s2))
        self.boarding_mean_s = float(boarding_mean_s)
        self.boarding_std_s = float(boarding_std_s)
        self.boarding_min_s = float(boarding_min_s)
        self.fixed_dwell_s = float(fixed_dwell_s)
        if motion is None:
            if self.acceleration_floors_per_s2 is None:
                motion = SimpleLinearMotionModel(self.max_speed_floors_per_s)
            else:
                motion = KinematicMotionModel(self.max_speed_floors_per_s,
                                              self.acceleration_floors_per_s2)
        self.motion = motion

    def serves(self, floor):
        return self.floors.contains(floor)

    def serves_pair(self, src, dst):
        return self.floors.contains(src) and self.floors.contains(dst)

    def stop_time_estimate(self, n_in, n_out):
        """T_stop_est = door_open + (n_in + n_out) * boarding.mean + door_close."""
        return (self.door_open_s + self.fixed_dwell_s
                + (n_in + n_out) * self.boarding_mean_s + self.door_close_s)

    @classmethod
    def from_dict(cls, d):
        bt = d.get("boarding_time_s") or {"mean": 0.0, "std": 0.0, "min": 0.0}
        motion = None
        if "_motion" in d:
            motion = motion_from_dict(d["_motion"])
        return cls(
            d["id"], d["floors"], d["initial_floor"], d["max_weight_kg"], d["max_persons"],
            d["door_open_s"], d["door_close_s"], d["max_speed_floors_per_s"],
            d.get("acceleration_floors_per_s2"), bt["mean"], bt["std"], bt["min"],
            d.get("_fixed_dwell_s", 0.0), motion)

    def to_dict(self, extensions=False):
        out = {
            "id": self.id,
            "floors": self.floors.to_json(),
            "initial_floor": self.initial_floor,
            "max_weight_kg": self.max_weight_kg,
            "max_persons": self.max_persons,
            "door_open_s": self.door_open_s,
            "door_close_s": self.door_close_s,
            "max_speed_floors_per_s": self.max_speed_floors_per_s,
            "acceleration_floors_per_s2": self.acceleration_floors_per_s2,
            "boarding_time_s": {"mean": self.boarding_mean_s, "std": self.boarding_std_s,
                                "min": self.boarding_min_s},
        }
        if self.acceleration_floors_per_s2 is None:
            out["acceleration_floors_per_s2"] = 1.0  # placeholder (linear model in use)
        if extensions:
            if self.fixed_dwell_s:
                out["_fixed_dwell_s"] = self.fixed_dwell_s
            if self.motion.kind != "kinematic":
                out["_motion"] = self.motion.to_dict()
        return out


class BuildingConfig(object):
    __slots__ = ("name", "address", "floors", "metadata", "elevators", "_by_id")

    def __init__(self, name, floors, elevators, address=None, metadata=None):
        self.name = name
        self.address = address
        self.floors = FloorSet.from_json(floors)
        self.metadata = metadata if metadata is not None else {}
        self.elevators = list(elevators)
        self._by_id = {}
        for e in self.elevators:
            self._by_id[e.id] = e

    def get_elevator(self, elevator_id):
        return self._by_id.get(elevator_id)

    def elevator_ids(self):
        return [e.id for e in self.elevators]

    def lobby_floor(self):
        lf = self.metadata.get("lobby_floor") if self.metadata else None
        if lf is not None and self.floors.contains(lf):
            return lf
        if self.floors.contains(0):
            return 0
        return self.floors.min_floor

    def elevators_serving(self, src, dst):
        return [e for e in self.elevators if e.serves_pair(src, dst)]

    @classmethod
    def from_dict(cls, d):
        elevators = [ElevatorSpec.from_dict(e) for e in d["elevators"]]
        return cls(d["name"], d["floors"], elevators, d.get("address"), d.get("metadata"))

    def to_dict(self, extensions=False):
        out = {"name": self.name, "floors": self.floors.to_json()}
        if self.address is not None:
            out["address"] = self.address
        if self.metadata:
            out["metadata"] = self.metadata
        out["elevators"] = [e.to_dict(extensions) for e in self.elevators]
        return out


class SimulationConfig(object):
    """Root contract object: ``{"seed": int, "building": Building}``."""

    __slots__ = ("seed", "building")

    def __init__(self, seed, building):
        self.seed = int(seed)
        self.building = building

    @classmethod
    def from_dict(cls, d):
        return cls(d.get("seed", 0), BuildingConfig.from_dict(d["building"]))

    def to_dict(self, extensions=False):
        return {"seed": self.seed, "building": self.building.to_dict(extensions)}


class Request(object):
    """One passenger call (p_i = 1)."""

    __slots__ = ("request_id", "time_s", "src", "dst")

    def __init__(self, request_id, time_s, src, dst):
        self.request_id = str(request_id)
        self.time_s = float(time_s)
        self.src = int(src)
        self.dst = int(dst)

    def direction(self):
        return UP if self.dst > self.src else DOWN

    @classmethod
    def from_dict(cls, d):
        return cls(d["request_id"], d["time_s"], d["src"], d["dst"])

    def to_dict(self):
        return {"request_id": self.request_id, "time_s": self.time_s,
                "src": self.src, "dst": self.dst}

    def __repr__(self):
        return "Request(%s, t=%.3f, %d->%d)" % (self.request_id, self.time_s, self.src, self.dst)


class Response(object):
    """Final, immutable allocation of a request to an elevator."""

    __slots__ = ("request_id", "elevator_id")

    def __init__(self, request_id, elevator_id):
        self.request_id = str(request_id)
        self.elevator_id = str(elevator_id)

    @classmethod
    def from_dict(cls, d):
        return cls(d["request_id"], d["elevator_id"])

    def to_dict(self):
        return {"request_id": self.request_id, "elevator_id": self.elevator_id}

    def __repr__(self):
        return "Response(%s -> %s)" % (self.request_id, self.elevator_id)


class ElevatorState(object):
    """Snapshot of a car pushed from the simulator to the allocator.

    ``floor`` is an int (last passed floor while moving).  ``door_status`` is an
    optional extension ("closed" | "open" | "blocked") that our simulator emits
    only when the door-obstruction sensor is enabled; contract peers omit it.
    """

    __slots__ = ("elevator_id", "time_s", "floor", "queue", "persons", "load_kg", "door_status")

    def __init__(self, elevator_id, time_s, floor, queue, persons=None, load_kg=None,
                 door_status=None):
        self.elevator_id = str(elevator_id)
        self.time_s = float(time_s)
        self.floor = int(floor)
        self.queue = [int(q) for q in queue]
        self.persons = None if persons is None else int(persons)
        self.load_kg = None if load_kg is None else float(load_kg)
        self.door_status = door_status

    @classmethod
    def from_dict(cls, d):
        return cls(d["elevator_id"], d["time_s"], d["floor"], d.get("queue", []),
                   d.get("persons"), d.get("load_kg"), d.get("door_status"))

    def to_dict(self):
        out = {"elevator_id": self.elevator_id, "time_s": self.time_s,
               "floor": self.floor, "queue": list(self.queue)}
        if self.persons is not None:
            out["persons"] = self.persons
        if self.load_kg is not None:
            out["load_kg"] = self.load_kg
        if self.door_status is not None:
            out["door_status"] = self.door_status
        return out
