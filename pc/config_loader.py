"""Configuration loading (Strict & Flexible modes), contract validation and
contract CSV I/O.

Strict mode (default)
    ``config.json`` must satisfy the JSON Schema of ``docs/CONTRACT.md``
    (``additionalProperties: false`` everywhere) *and* all 8 non-schema rules.

Flexible / fallback mode (``strict=False``)
    Accepts external JSON formats (e.g. the legacy Ariel ``_minFloor`` /
    ``_elevators`` / ``_speed`` format).  Missing door/boarding data defaults
    to a 10 s stop cycle; missing acceleration selects ``SimpleLinearMotionModel``.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
from typing import Any, Iterable

from shared.models import (BuildingConfig, ElevatorSpec, FloorSet, Request, Response,
                           SimulationConfig)
from shared.physics import KinematicMotionModel, SimpleLinearMotionModel

REQUESTS_HEADER = ["request_id", "time_s", "src", "dst"]
OUTPUT_HEADER = ["request_id", "time_s", "src", "dst", "elevator_id", "event", "floor"]
EVENTS = ("ASSIGN", "PICKUP", "DROPOFF")
BUILDING_TYPES = ["office", "residential", "hotel", "hospital", "mixed"]

# --------------------------------------------------------------------------
# JSON Schema (mirrors docs/elevator-contract.schema.json)
# --------------------------------------------------------------------------
CONTRACT_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "elevator-contract.schema.json",
    "title": "SimulationConfig",
    "type": "object",
    "additionalProperties": False,
    "required": ["seed", "building"],
    "properties": {
        "seed": {"type": "integer"},
        "building": {"$ref": "#/$defs/Building"},
    },
    "$defs": {
        "Floors": {
            "oneOf": [
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["min", "max"],
                    "properties": {"min": {"type": "integer"}, "max": {"type": "integer"}},
                },
                {
                    "type": "array",
                    "minItems": 1,
                    "uniqueItems": True,
                    "items": {"type": "integer"},
                },
            ]
        },
        "Metadata": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "building_type": {"type": "string", "enum": BUILDING_TYPES},
                "lobby_floor": {"type": "integer"},
                "occupants": {"type": "integer", "minimum": 0},
                "timezone": {"type": "string"},
                "notes": {"type": "string"},
            },
        },
        "BoardingTime": {
            "type": "object",
            "additionalProperties": False,
            "required": ["mean", "std", "min"],
            "properties": {
                "mean": {"type": "number", "exclusiveMinimum": 0},
                "std": {"type": "number", "minimum": 0},
                "min": {"type": "number", "minimum": 0},
            },
        },
        "Elevator": {
            "type": "object",
            "additionalProperties": False,
            "required": ["id", "floors", "initial_floor", "max_weight_kg", "max_persons",
                         "door_open_s", "door_close_s", "max_speed_floors_per_s",
                         "acceleration_floors_per_s2", "boarding_time_s"],
            "properties": {
                "id": {"type": "string"},
                "floors": {"$ref": "#/$defs/Floors"},
                "initial_floor": {"type": "integer"},
                "max_weight_kg": {"type": "number", "exclusiveMinimum": 0},
                "max_persons": {"type": "integer", "minimum": 1},
                "door_open_s": {"type": "number", "minimum": 0},
                "door_close_s": {"type": "number", "minimum": 0},
                "max_speed_floors_per_s": {"type": "number", "exclusiveMinimum": 0},
                "acceleration_floors_per_s2": {"type": "number", "exclusiveMinimum": 0},
                "boarding_time_s": {"$ref": "#/$defs/BoardingTime"},
            },
        },
        "Building": {
            "type": "object",
            "additionalProperties": False,
            "required": ["name", "floors", "elevators"],
            "properties": {
                "name": {"type": "string"},
                "address": {"type": "string"},
                "floors": {"$ref": "#/$defs/Floors"},
                "metadata": {"$ref": "#/$defs/Metadata"},
                "elevators": {"type": "array", "minItems": 1,
                              "items": {"$ref": "#/$defs/Elevator"}},
            },
        },
        "Request": {
            "type": "object",
            "additionalProperties": False,
            "required": ["request_id", "time_s", "src", "dst"],
            "properties": {
                "request_id": {"type": "string"},
                "time_s": {"type": "number", "minimum": 0},
                "src": {"type": "integer"},
                "dst": {"type": "integer"},
            },
        },
        "Response": {
            "type": "object",
            "additionalProperties": False,
            "required": ["request_id", "elevator_id"],
            "properties": {
                "request_id": {"type": "string"},
                "elevator_id": {"type": "string"},
            },
        },
        "ElevatorState": {
            "type": "object",
            "additionalProperties": False,
            "required": ["elevator_id", "time_s", "floor", "queue"],
            "properties": {
                "elevator_id": {"type": "string"},
                "time_s": {"type": "number", "minimum": 0},
                "floor": {"type": "integer"},
                "queue": {"type": "array", "items": {"type": "integer"}},
                "persons": {"type": "integer", "minimum": 0},
                "load_kg": {"type": "number", "minimum": 0},
            },
        },
    },
}


class ContractError(ValueError):
    """Raised when a config / request list / output violates the contract."""

    def __init__(self, errors: list[str] | str):
        if isinstance(errors, str):
            errors = [errors]
        self.errors = list(errors)
        super().__init__("; ".join(self.errors) if self.errors else "contract violation")


# --------------------------------------------------------------------------
# Minimal JSON-Schema validator (subset used by the contract) - no deps.
# --------------------------------------------------------------------------
def _type_ok(value: Any, t: str) -> bool:
    if t == "object":
        return isinstance(value, dict)
    if t == "array":
        return isinstance(value, list)
    if t == "string":
        return isinstance(value, str)
    if t == "boolean":
        return isinstance(value, bool)
    if t == "integer":
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            return True
        return isinstance(value, float) and value.is_integer() and math.isfinite(value)
    if t == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    if t == "null":
        return value is None
    return False


def _resolve(schema: dict, root: dict) -> dict:
    ref = schema.get("$ref")
    if ref:
        if not ref.startswith("#/"):
            raise ValueError("unsupported $ref " + ref)
        node: Any = root
        for part in ref[2:].split("/"):
            node = node[part]
        return node
    return schema


def schema_errors(value: Any, schema: dict | None = None, root: dict | None = None,
                  path: str = "$") -> list[str]:
    """Validate ``value`` against the supported JSON-Schema subset."""
    if schema is None:
        schema = CONTRACT_SCHEMA
    if root is None:
        root = schema
    schema = _resolve(schema, root)
    errs: list[str] = []

    if "oneOf" in schema:
        matches = 0
        sub_errs: list[str] = []
        for sub in schema["oneOf"]:
            e = schema_errors(value, sub, root, path)
            if not e:
                matches += 1
            else:
                sub_errs.extend(e)
        if matches != 1:
            errs.append("%s: must match exactly one schema in oneOf (%s)" % (
                path, "; ".join(sub_errs[:3]) if matches == 0 else "matched %d" % matches))
        return errs

    t = schema.get("type")
    if t is not None and not _type_ok(value, t):
        return ["%s: expected %s, got %s" % (path, t, type(value).__name__)]

    if "enum" in schema and value not in schema["enum"]:
        errs.append("%s: %r not in %r" % (path, value, schema["enum"]))
    if "minimum" in schema and _type_ok(value, "number") and value < schema["minimum"]:
        errs.append("%s: %r < minimum %r" % (path, value, schema["minimum"]))
    if "exclusiveMinimum" in schema and _type_ok(value, "number") and value <= schema["exclusiveMinimum"]:
        errs.append("%s: %r must be > %r" % (path, value, schema["exclusiveMinimum"]))

    if isinstance(value, dict):
        props = schema.get("properties", {})
        for req in schema.get("required", []):
            if req not in value:
                errs.append("%s: missing required property '%s'" % (path, req))
        if schema.get("additionalProperties") is False:
            for k in value:
                if k not in props:
                    errs.append("%s: additional property '%s' is not allowed" % (path, k))
        for k, sub in props.items():
            if k in value:
                errs.extend(schema_errors(value[k], sub, root, "%s.%s" % (path, k)))

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errs.append("%s: needs at least %d item(s)" % (path, schema["minItems"]))
        if schema.get("uniqueItems"):
            seen = set()
            for v in value:
                key = json.dumps(v, sort_keys=True)
                if key in seen:
                    errs.append("%s: items must be unique (duplicate %s)" % (path, key))
                    break
                seen.add(key)
        if "items" in schema:
            for i, v in enumerate(value):
                errs.extend(schema_errors(v, schema["items"], root, "%s[%d]" % (path, i)))
    return errs


# --------------------------------------------------------------------------
# Contract validator
# --------------------------------------------------------------------------
def _floors_from_raw(raw: Any) -> FloorSet | None:
    try:
        return FloorSet.from_json(raw)
    except Exception:  # noqa: BLE001 - invalid floors are reported elsewhere
        return None


class ContractValidator:
    """JSON Schema + the 8 non-schema contract rules."""

    # ---- config -------------------------------------------------------
    @staticmethod
    def config_errors(data: dict) -> list[str]:
        errs = schema_errors(data)
        b = data.get("building") if isinstance(data, dict) else None
        if not isinstance(b, dict):
            return errs
        # Rule 4: every range Floors has max >= min (checked before building FloorSets)
        ranges = [("building.floors", b.get("floors"))]
        for i, e in enumerate(b.get("elevators") or []):
            if isinstance(e, dict):
                ranges.append(("building.elevators[%d].floors" % i, e.get("floors")))
        range_ok = True
        for where, fl in ranges:
            if isinstance(fl, dict) and isinstance(fl.get("min"), int) and isinstance(fl.get("max"), int):
                if fl["max"] < fl["min"]:
                    errs.append("Rule 4: %s range max (%d) < min (%d)" % (where, fl["max"], fl["min"]))
                    range_ok = False
        if errs and not range_ok:
            return errs
        errs.extend(ContractValidator._semantic_errors(b))
        return errs

    @staticmethod
    def _semantic_errors(b: dict) -> list[str]:
        errs: list[str] = []
        bfloors = _floors_from_raw(b.get("floors"))
        elevators = [e for e in (b.get("elevators") or []) if isinstance(e, dict)]
        # Rule 1: unique ids
        seen: set = set()
        for e in elevators:
            eid = e.get("id")
            if eid in seen:
                errs.append("Rule 1: duplicate elevator id '%s'" % eid)
            seen.add(eid)
        for e in elevators:
            eid = e.get("id")
            efloors = _floors_from_raw(e.get("floors"))
            # Rule 2: subset
            if efloors is not None and bfloors is not None and not efloors.is_subset_of(bfloors):
                extra = [f for f in efloors.all_floors() if not bfloors.contains(f)]
                errs.append("Rule 2: elevator '%s' floors %s not in building floors" % (eid, extra[:5]))
            # Rule 3: initial floor
            init = e.get("initial_floor")
            if efloors is not None and isinstance(init, int) and not efloors.contains(init):
                errs.append("Rule 3: elevator '%s' initial_floor %s not in its floors" % (eid, init))
            # Rule 5: boarding min <= mean
            bt = e.get("boarding_time_s")
            if isinstance(bt, dict) and _type_ok(bt.get("min"), "number") and _type_ok(bt.get("mean"), "number"):
                if bt["min"] > bt["mean"]:
                    errs.append("Rule 5: elevator '%s' boarding_time_s.min (%s) > mean (%s)" % (
                        eid, bt["min"], bt["mean"]))
        # Rule 7: lobby floor
        md = b.get("metadata")
        if isinstance(md, dict) and "lobby_floor" in md and bfloors is not None:
            if not bfloors.contains(md["lobby_floor"]):
                errs.append("Rule 7: metadata.lobby_floor %s not in building floors" % md["lobby_floor"])
        return errs

    @staticmethod
    def object_config_errors(cfg: SimulationConfig) -> list[str]:
        """Semantic rules on an already-built (e.g. flexible) config."""
        b = cfg.building
        errs: list[str] = []
        ids = [e.id for e in b.elevators]
        if len(set(ids)) != len(ids):
            errs.append("Rule 1: duplicate elevator ids %s" % ids)
        for e in b.elevators:
            if not e.floors.is_subset_of(b.floors):
                errs.append("Rule 2: elevator '%s' floors not subset of building floors" % e.id)
            if not e.floors.contains(e.initial_floor):
                errs.append("Rule 3: elevator '%s' initial_floor not in its floors" % e.id)
            if e.boarding_min_s > e.boarding_mean_s and e.boarding_mean_s > 0:
                errs.append("Rule 5: elevator '%s' boarding min > mean" % e.id)
        lf = b.metadata.get("lobby_floor") if b.metadata else None
        if lf is not None and not b.floors.contains(lf):
            errs.append("Rule 7: lobby_floor not in building floors")
        return errs

    # ---- requests -----------------------------------------------------
    @staticmethod
    def request_errors(requests: Iterable[Request], cfg: SimulationConfig,
                       check_sorted: bool = True) -> list[str]:
        errs: list[str] = []
        seen: set = set()
        prev_t = -math.inf
        for r in requests:
            if r.request_id in seen:
                errs.append("duplicate request_id '%s'" % r.request_id)
            seen.add(r.request_id)
            if r.time_s < 0:
                errs.append("request '%s' has negative time_s" % r.request_id)
            if check_sorted and r.time_s < prev_t:
                errs.append("requests not sorted by time_s at '%s'" % r.request_id)
            prev_t = max(prev_t, r.time_s)
            # Rule 6
            if r.src == r.dst:
                errs.append("Rule 6: request '%s' has src == dst (%d)" % (r.request_id, r.src))
            elif not cfg.building.elevators_serving(r.src, r.dst):
                errs.append("Rule 6: no elevator serves both %d and %d (request '%s')" % (
                    r.src, r.dst, r.request_id))
        return errs

    # ---- responses ----------------------------------------------------
    @staticmethod
    def response_errors(pairs: Iterable[tuple[Request, Response]], cfg: SimulationConfig) -> list[str]:
        errs: list[str] = []
        for req, resp in pairs:
            if resp.request_id != req.request_id:
                errs.append("Response id '%s' does not match request '%s'" % (resp.request_id, req.request_id))
            spec = cfg.building.get_elevator(resp.elevator_id)
            if spec is None:
                errs.append("Rule 8: response for '%s' uses unknown elevator '%s'" % (
                    req.request_id, resp.elevator_id))
            elif not spec.serves_pair(req.src, req.dst):
                errs.append("Rule 8: elevator '%s' does not serve %d->%d (request '%s')" % (
                    resp.elevator_id, req.src, req.dst, req.request_id))
        return errs

    # ---- output.csv invariants ---------------------------------------
    @staticmethod
    def output_errors(rows: list[dict], requests: list[Request], cfg: SimulationConfig,
                      header: list[str] | None = None) -> list[str]:
        """Check output.csv invariants.

        * exact header; every input request is eventually served (directly or
          through its ``<id>_retryN`` chain)
        * served ids have exactly ASSIGN, PICKUP, DROPOFF (one each)
        * ASSIGN <= PICKUP < DROPOFF, ASSIGN at request time
        * floors: ASSIGN/PICKUP at src, DROPOFF at dst; elevator serves both
        """
        errs: list[str] = []
        if header is not None and header != OUTPUT_HEADER:
            errs.append("output header %r != %r" % (header, OUTPUT_HEADER))
        by_id: dict[str, list[dict]] = {}
        for row in rows:
            by_id.setdefault(row["request_id"], []).append(row)
        req_by_id = {r.request_id: r for r in requests}
        for rid, rws in by_id.items():
            events = [r["event"] for r in rws]
            for ev in events:
                if ev not in EVENTS:
                    errs.append("'%s': unknown event %s" % (rid, ev))
            base = rid.split("_retry")[0]
            if base not in req_by_id:
                errs.append("'%s': not in requests and not a retry of a known request" % rid)
                continue
            req = req_by_id[base]
            r0 = rws[0]
            if int(r0["src"]) != req.src or int(r0["dst"]) != req.dst:
                errs.append("'%s': src/dst differ from request" % rid)
            eids = {r["elevator_id"] for r in rws}
            if len(eids) != 1:
                errs.append("'%s': reassigned between elevators %s" % (rid, sorted(eids)))
            spec = cfg.building.get_elevator(r0["elevator_id"])
            if spec is None or not spec.serves_pair(req.src, req.dst):
                errs.append("Rule 8: '%s' assigned to elevator '%s' that cannot serve %d->%d" % (
                    rid, r0["elevator_id"], req.src, req.dst))
            if events.count("ASSIGN") != 1:
                errs.append("'%s': expected exactly one ASSIGN" % rid)
                continue
            t = {r["event"]: float(r["time_s"]) for r in rws}
            fl = {r["event"]: int(r["floor"]) for r in rws}
            if fl.get("ASSIGN") != req.src:
                errs.append("'%s': ASSIGN floor != src" % rid)
            if rid == base and abs(t["ASSIGN"] - req.time_s) > 1e-3:
                errs.append("'%s': ASSIGN time %s != request time %s" % (rid, t["ASSIGN"], req.time_s))
            if events == ["ASSIGN"]:
                continue  # assignment superseded by a retry (car arrived full)
            if sorted(events) != sorted(EVENTS):
                errs.append("'%s': expected ASSIGN, PICKUP, DROPOFF, got %s" % (rid, events))
                continue
            if not (t["ASSIGN"] - 1e-6 <= t["PICKUP"] < t["DROPOFF"]):
                errs.append("'%s': times violate ASSIGN <= PICKUP < DROPOFF (%s)" % (rid, t))
            if fl["PICKUP"] != req.src:
                errs.append("'%s': PICKUP floor %s != src %s" % (rid, fl["PICKUP"], req.src))
            if fl["DROPOFF"] != req.dst:
                errs.append("'%s': DROPOFF floor %s != dst %s" % (rid, fl["DROPOFF"], req.dst))
        # every request served by exactly one id in its chain
        served: dict[str, int] = {}
        for rid, rws in by_id.items():
            if any(r["event"] == "DROPOFF" for r in rws):
                base = rid.split("_retry")[0]
                served[base] = served.get(base, 0) + 1
        for r in requests:
            n = served.get(r.request_id, 0)
            if n == 0:
                errs.append("request '%s' was never served" % r.request_id)
            elif n > 1:
                errs.append("request '%s' served %d times" % (r.request_id, n))
        return errs


# --------------------------------------------------------------------------
# Loader
# --------------------------------------------------------------------------
def _first(d: dict, keys: Iterable[str], default: Any = None) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return default


class ConfigLoader:
    """Load ``SimulationConfig`` from a path, JSON text or dict."""

    @staticmethod
    def read_json(source: Any) -> dict:
        if isinstance(source, dict):
            return source
        if isinstance(source, (str, os.PathLike)) and os.path.exists(str(source)):
            with open(source, "r", encoding="utf-8-sig") as fh:
                return json.load(fh)
        if isinstance(source, str):
            return json.loads(source)
        raise ContractError("cannot read config from %r" % (source,))

    @classmethod
    def load(cls, source: Any, strict: bool = True) -> SimulationConfig:
        data = cls.read_json(source)
        errs = ContractValidator.config_errors(data)
        if not errs:
            return SimulationConfig.from_dict(data)
        if strict:
            raise ContractError(errs)
        try:
            cfg = cls._flexible(data)
        except (ValueError, KeyError, TypeError) as exc:
            raise ContractError(f"flexible mode: {exc}") from exc
        sem = ContractValidator.object_config_errors(cfg)
        if sem:
            raise ContractError(sem)
        return cfg

    @staticmethod
    def is_contract_valid(source: Any) -> bool:
        try:
            return not ContractValidator.config_errors(ConfigLoader.read_json(source))
        except Exception:  # noqa: BLE001
            return False

    # ---- flexible / fallback -------------------------------------------
    @classmethod
    def _flexible(cls, data: dict) -> SimulationConfig:
        b = data.get("building") if isinstance(data.get("building"), dict) else data
        raw_elevators = _first(b, ("elevators", "_elevators", "Elevators", "lifts"))
        if not raw_elevators:
            raise ContractError("flexible mode: no elevators list found")

        def floors_of(d: dict) -> FloorSet | None:
            if "floors" in d:
                return FloorSet.from_json(d["floors"])
            lo = _first(d, ("min_floor", "minFloor", "_minFloor", "min"))
            hi = _first(d, ("max_floor", "maxFloor", "_maxFloor", "max"))
            if lo is not None and hi is not None:
                return FloorSet.from_range(int(lo), int(hi))
            return None

        bfloors = floors_of(b)
        elevators: list[ElevatorSpec] = []
        all_floors: set[int] = set()
        pending = []
        for i, e in enumerate(raw_elevators):
            efl = floors_of(e) or bfloors
            if efl is None:
                raise ContractError("flexible mode: elevator %d has no floors" % i)
            all_floors.update(efl.all_floors())
            pending.append((i, e, efl))
        if bfloors is None:
            bfloors = FloorSet(sorted(all_floors))

        for i, e, efl in pending:
            raw_id = _first(e, ("id", "_id", "name", "elevator_id"), i)
            eid = str(raw_id)
            speed = float(_first(e, ("max_speed_floors_per_s", "speed", "_speed", "max_speed", "velocity"), 1.0))
            accel = _first(e, ("acceleration_floors_per_s2", "acceleration", "_acceleration", "accel"))
            door_open = _first(e, ("door_open_s", "_openTime", "open_time", "openTime", "door_open_time"))
            door_close = _first(e, ("door_close_s", "_closeTime", "close_time", "closeTime", "door_close_time"))
            boarding = _first(e, ("boarding_time_s", "boarding_time", "_boardingTime"))
            doors_missing = door_open is None and door_close is None
            door_open = 2.0 if door_open is None else float(door_open)
            door_close = 2.0 if door_close is None else float(door_close)
            fixed_dwell = 0.0
            if boarding is None:
                b_mean = b_std = b_min = 0.0
                if doors_missing:
                    fixed_dwell = max(0.0, 10.0 - door_open - door_close)  # 10 s stop cycle
            elif isinstance(boarding, dict):
                b_mean = float(boarding.get("mean", 1.0))
                b_std = float(boarding.get("std", 0.0))
                b_min = float(boarding.get("min", 0.0))
            else:
                b_mean, b_std, b_min = float(boarding), 0.0, 0.0
            start_delay = float(_first(e, ("start_delay_s", "_startTime", "start_time", "startTime"), 0.0))
            stop_delay = float(_first(e, ("stop_delay_s", "_stopTime", "stop_time", "stopTime"), 0.0))
            if accel is not None:
                motion = KinematicMotionModel(speed, float(accel))
            else:
                motion = SimpleLinearMotionModel(speed, start_delay, stop_delay)
            persons = int(_first(e, ("max_persons", "capacity", "_capacity", "max_capacity"), 15))
            weight = float(_first(e, ("max_weight_kg", "max_weight", "_maxWeight", "maxWeight"), persons * 80.0))
            init = _first(e, ("initial_floor", "_initialFloor", "start_floor", "_currentFloor", "initialFloor"))
            init = efl.nearest_valid_floor(0) if init is None else int(init)
            elevators.append(ElevatorSpec(
                eid, efl, init, weight, persons, door_open, door_close, speed,
                None if accel is None else float(accel), b_mean, b_std, b_min,
                fixed_dwell, motion))

        md = b.get("metadata") if isinstance(b.get("metadata"), dict) else {}
        building = BuildingConfig(str(_first(b, ("name", "_name"), "External Building")), bfloors,
                                  elevators, _first(b, ("address",)), dict(md))
        return SimulationConfig(int(data.get("seed", 0) or 0), building)


# --------------------------------------------------------------------------
# CSV I/O
# --------------------------------------------------------------------------
def fmt_time(t: float) -> str:
    return "%.3f" % t


def natural_key(rid: str) -> tuple:
    head = rid.rstrip("0123456789")
    tail = rid[len(head):]
    return (head, int(tail) if tail else -1, rid)


def sort_requests(requests: list[Request]) -> list[Request]:
    return sorted(requests, key=lambda r: (r.time_s, natural_key(r.request_id)))


def write_requests_csv(path: str, requests: list[Request]) -> None:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(REQUESTS_HEADER)
        for r in sort_requests(requests):
            w.writerow([r.request_id, fmt_time(r.time_s), r.src, r.dst])


def _csv_text(source: str) -> str:
    if "\n" not in source and os.path.exists(source):
        with open(source, "r", encoding="utf-8-sig") as fh:
            return fh.read()
    return source.lstrip("\ufeff")


def read_requests_csv(source: str) -> list[Request]:
    """Read requests from a path or CSV text (exact contract header)."""
    reader = csv.reader(io.StringIO(_csv_text(source)))
    rows = [r for r in reader if r and any(c.strip() for c in r)]
    if not rows:
        return []
    header = [c.strip() for c in rows[0]]
    if header != REQUESTS_HEADER:
        raise ContractError("requests.csv header %r != %r" % (header, REQUESTS_HEADER))
    out = []
    for r in rows[1:]:
        out.append(Request(r[0].strip(), float(r[1]), int(r[2]), int(r[3])))
    return out


def write_output_csv(path: str, rows: list[dict]) -> None:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(OUTPUT_HEADER)
        for r in rows:
            w.writerow([r["request_id"], fmt_time(float(r["time_s"])), r["src"], r["dst"],
                        r["elevator_id"], r["event"], r["floor"]])


def output_rows_to_csv_text(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(OUTPUT_HEADER)
    for r in rows:
        w.writerow([r["request_id"], fmt_time(float(r["time_s"])), r["src"], r["dst"],
                    r["elevator_id"], r["event"], r["floor"]])
    return buf.getvalue()


def read_output_csv(source: str) -> tuple[list[str], list[dict]]:
    reader = csv.reader(io.StringIO(_csv_text(source)))
    rows = [r for r in reader if r and any(c.strip() for c in r)]
    if not rows:
        return [], []
    header = [c.strip() for c in rows[0]]
    out = []
    for r in rows[1:]:
        d = dict(zip(header, [c.strip() for c in r]))
        d["time_s"] = float(d["time_s"])
        d["src"] = int(d["src"])
        d["dst"] = int(d["dst"])
        d["floor"] = int(d["floor"])
        out.append(d)
    return header, out


def load_algo_params(source: Any = None):
    """Load optional ``algo_config.json`` into :class:`shared.allocator.AlgoParams`."""
    from shared.allocator import AlgoParams

    if source is None:
        return AlgoParams()
    data = ConfigLoader.read_json(source)
    return AlgoParams.from_dict(data)
