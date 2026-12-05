"""FastAPI backend for the Hybrid Local Web UI (Replay, Live WebSocket, Benchmark)."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from pc.benchmark import (
    DEFAULT_ALGORITHMS,
    DEFAULT_SCENARIOS,
    format_benchmark_markdown,
    run_benchmark_on_requests,
    run_multi_scenario_benchmark,
)
from pc.config_loader import (
    ConfigLoader,
    ContractError,
    ContractValidator,
    output_rows_to_csv_text,
    read_output_csv,
    read_requests_csv,
)
from pc.generator import RequestGenerator, SCENARIOS
from pc.simulator import DESSimulator, compute_metrics, read_trace_jsonl
from shared.allocator import AlgoParams, base_request_id, make_allocator
from shared.models import Request, SimulationConfig

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
WEB_DIR = ROOT_DIR / "web"


def _safe_data_path(name: str) -> Path:
    """Resolve a filename strictly inside ``data/`` (prevents path traversal)."""
    candidate = (DATA_DIR / name).resolve()
    data_root = DATA_DIR.resolve()
    if data_root not in candidate.parents and candidate != data_root:
        raise HTTPException(status_code=400, detail="Invalid dataset filename")
    if not candidate.exists() or not candidate.is_file():
        raise HTTPException(status_code=404, detail=f"Dataset not found: {name}")
    return candidate


def _load_config_from_payload(
    config_name: Optional[str],
    config_json: Optional[Any],
    strict: bool = True,
) -> SimulationConfig:
    if config_json is not None:
        src = config_json
    else:
        name = config_name or "example.config.json"
        src = str(_safe_data_path(name))
    try:
        return ConfigLoader.load(src, strict=strict)
    except (ContractError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _building_summary(cfg: SimulationConfig) -> dict[str, Any]:
    b = cfg.building
    return {
        "name": b.name,
        "address": b.address,
        "seed": cfg.seed,
        "min_floor": b.floors.min_floor,
        "max_floor": b.floors.max_floor,
        "floors": b.floors.all_floors(),
        "lobby_floor": b.lobby_floor(),
        "metadata": dict(b.metadata or {}),
        "elevators": [
            {
                "id": e.id,
                "floors": e.floors.all_floors(),
                "min_floor": e.floors.min_floor,
                "max_floor": e.floors.max_floor,
                "initial_floor": e.initial_floor,
                "max_persons": e.max_persons,
                "max_weight_kg": e.max_weight_kg,
                "door_open_s": e.door_open_s,
                "door_close_s": e.door_close_s,
                "boarding_mean_s": e.boarding_mean_s,
                "fixed_dwell_s": e.fixed_dwell_s,
                "max_speed_floors_per_s": e.max_speed_floors_per_s,
                "acceleration_floors_per_s2": e.acceleration_floors_per_s2,
                "motion": e.motion.to_dict(),
            }
            for e in b.elevators
        ],
    }


def reconstruct_replay_timeline(
    config: SimulationConfig,
    output_rows: list[dict[str, Any]],
    trace: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Build a compact client-playable timeline with exact kinematic motion phases.

    Uses ``trace.jsonl`` when supplied; otherwise reconstructs every travel leg
    strictly from ``config.json`` + ``output.csv`` using ``spec.motion.plan()``.
    """
    b = config.building
    # Reconstruct original Request list from ASSIGN rows (base requests only)
    req_map: dict[str, Request] = {}
    passengers: dict[str, dict[str, Any]] = {}
    for row in output_rows:
        rid = row["request_id"]
        ev = row["event"]
        t = float(row["time_s"])
        src, dst = int(row["src"]), int(row["dst"])
        eid = row["elevator_id"]
        base = base_request_id(rid)
        if rid == base and ev == "ASSIGN":
            req_map[base] = Request(base, t, src, dst)
        rec = passengers.setdefault(
            base,
            {
                "id": base,
                "src": src,
                "dst": dst,
                "assign_s": t if rid == base else None,
                "pickup_s": None,
                "dropoff_s": None,
                "elevator_id": eid,
                "retries": 0,
                "assignments": [],
            },
        )
        if ev == "ASSIGN":
            if rec["assign_s"] is None or t < rec["assign_s"]:
                rec["assign_s"] = t
            if rid != base:
                rec["retries"] += 1
            rec["elevator_id"] = eid
            rec["assignments"].append({"time_s": round(t, 4), "request_id": rid, "elevator_id": eid})
        elif ev == "PICKUP":
            rec["pickup_s"] = round(t, 4)
            rec["elevator_id"] = eid
        elif ev == "DROPOFF":
            rec["dropoff_s"] = round(t, 4)
            rec["elevator_id"] = eid

    requests_list = sorted(req_map.values(), key=lambda r: (r.time_s, r.request_id))
    warnings = ContractValidator.output_errors(output_rows, requests_list, config)
    metrics = compute_metrics(output_rows, requests_list, config)

    intervals: dict[str, list[dict[str, Any]]] = {e.id: [] for e in b.elevators}
    hotspot_timeline: list[dict[str, Any]] = []
    duration_s = max((float(r["time_s"]) for r in output_rows), default=0.0)

    if trace:
        open_door: dict[str, Optional[dict[str, Any]]] = {e.id: None for e in b.elevators}
        active_move: dict[str, Optional[dict[str, Any]]] = {e.id: None for e in b.elevators}
        for item in trace:
            tp = item.get("type")
            t = float(item.get("time_s", 0.0))
            if t > duration_s:
                duration_s = t
            eid = item.get("elevator_id")
            if tp == "ASSIGN" and (item.get("hotspots") is not None or item.get("rho") is not None):
                hotspot_timeline.append(
                    {
                        "time_s": round(t, 3),
                        "rho": item.get("rho", 0.0),
                        "hotspots": item.get("hotspots") or [],
                        "dedication": item.get("dedication") or {},
                    }
                )
            if eid not in intervals:
                continue
            if tp == "MOVE":
                prev = active_move[eid]
                if prev is not None and prev["end_s"] > t:
                    prev["end_s"] = t
                seg_item = {
                    "kind": "parking" if item.get("kind") == "park" else "move",
                    "start_s": t,
                    "end_s": float(item["end_time_s"]),
                    "from_pos": float(item["from_pos"]),
                    "to_floor": int(item["to_floor"]),
                    "motion": item.get("motion"),
                }
                intervals[eid].append(seg_item)
                active_move[eid] = seg_item
                if seg_item["end_s"] > duration_s:
                    duration_s = seg_item["end_s"]
            elif tp == "DOOR_OPENING":
                active_move[eid] = None
                od = {
                    "kind": "opening",
                    "start_s": t,
                    "end_s": float(item.get("open_time_s", t)),
                    "floor": int(item["floor"]),
                }
                intervals[eid].append(od)
            elif tp == "DOOR_OPENED":
                od = {
                    "kind": "open",
                    "start_s": t,
                    "end_s": t + b.get_elevator(eid).door_close_s,
                    "floor": int(item["floor"]),
                }
                intervals[eid].append(od)
                open_door[eid] = od
            elif tp == "DOOR_BLOCKED":
                prev_od = open_door[eid]
                if prev_od is not None:
                    prev_od["end_s"] = max(prev_od["start_s"], t)
                dur = float(item.get("duration_s", 5.0))
                blk = {"kind": "blocked", "start_s": t, "end_s": t + dur, "floor": int(item["floor"])}
                intervals[eid].append(blk)
                open_door[eid] = blk
                if t + dur > duration_s:
                    duration_s = t + dur
            elif tp == "DOOR_CLEARED":
                prev_od = open_door[eid]
                if prev_od is not None:
                    prev_od["end_s"] = t
                cl = {
                    "kind": "closing",
                    "start_s": t,
                    "end_s": t + b.get_elevator(eid).door_close_s,
                    "floor": int(item["floor"]),
                }
                intervals[eid].append(cl)
                open_door[eid] = cl
            elif tp == "DOOR_CLOSED":
                prev_od = open_door[eid]
                if prev_od is not None:
                    prev_od["end_s"] = max(prev_od["start_s"], t)
                    open_door[eid] = None
            elif tp == "PARKED":
                active_move[eid] = None
    else:
        # Pure contract output.csv reconstruction using MotionModel.plan()
        stops_by_elev: dict[str, dict[tuple[int, int], dict[str, Any]]] = {e.id: {} for e in b.elevators}
        for row in output_rows:
            ev = row["event"]
            if ev not in ("PICKUP", "DROPOFF"):
                continue
            eid = row["elevator_id"]
            if eid not in stops_by_elev:
                continue
            t = float(row["time_s"])
            fl = int(row["floor"])
            key = (int(round(t * 1000)), fl)
            rec = stops_by_elev[eid].setdefault(key, {"open_s": t, "floor": fl, "count": 0})
            rec["count"] += 1

        for spec in b.elevators:
            stops = sorted(stops_by_elev[spec.id].values(), key=lambda x: (x["open_s"], x["floor"]))
            cur_floor = spec.initial_floor
            prev_close_s = 0.0
            for idx, st in enumerate(stops):
                t_open = st["open_s"]
                fl = st["floor"]
                t_arr = max(prev_close_s, t_open - spec.door_open_s)
                if fl != cur_floor:
                    seg = spec.motion.plan(float(cur_floor), 0.0, fl)
                    t_depart = max(prev_close_s, t_arr - seg.duration)
                    # Stretch duration slightly only if timestamps in an external file are tighter
                    actual_dur = max(0.0, t_arr - t_depart)
                    intervals[spec.id].append(
                        {
                            "kind": "move",
                            "start_s": round(t_depart, 4),
                            "end_s": round(t_depart + (actual_dur if actual_dur > 1e-6 else seg.duration), 4),
                            "from_pos": float(cur_floor),
                            "to_floor": fl,
                            "motion": seg.to_dict(),
                        }
                    )
                if t_open > t_arr + 1e-6:
                    intervals[spec.id].append(
                        {"kind": "opening", "start_s": round(t_arr, 4), "end_s": round(t_open, 4), "floor": fl}
                    )
                est_dwell = spec.fixed_dwell_s + st["count"] * spec.boarding_mean_s + spec.door_close_s
                next_cap = stops[idx + 1]["open_s"] - spec.door_open_s if idx + 1 < len(stops) else t_open + est_dwell
                t_close = min(t_open + max(est_dwell, 0.5), max(t_open + 0.1, next_cap))
                intervals[spec.id].append(
                    {"kind": "open", "start_s": round(t_open, 4), "end_s": round(t_close, 4), "floor": fl}
                )
                prev_close_s = t_close
                cur_floor = fl
                if t_close > duration_s:
                    duration_s = t_close

    # Compact event log for replay panel
    events_log = [
        {
            "time_s": round(float(r["time_s"]), 3),
            "type": r["event"],
            "request_id": r["request_id"],
            "elevator_id": r["elevator_id"],
            "floor": int(r["floor"]),
            "src": int(r["src"]),
            "dst": int(r["dst"]),
        }
        for r in sorted(output_rows, key=lambda x: (float(x["time_s"]), x["request_id"], x["event"]))
    ]

    return {
        "building": _building_summary(config),
        "duration_s": round(duration_s + 1.0, 3),
        "has_trace": bool(trace),
        "intervals": intervals,
        "passengers": list(passengers.values()),
        "events": events_log,
        "hotspot_timeline": hotspot_timeline,
        "metrics": metrics,
        "output_csv": output_rows_to_csv_text(output_rows),
        "contract_warnings": warnings[:20],
    }


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------
class ReplayRequest(BaseModel):
    config_name: Optional[str] = "example.config.json"
    config_json: Optional[Any] = None
    strict: bool = True
    output_name: Optional[str] = None
    output_csv: Optional[str] = None
    trace_name: Optional[str] = None
    trace_jsonl: Optional[str] = None
    # Quick generate-and-replay options when output_csv/output_name are omitted
    algorithm: str = "smart"
    scenario: str = "morning_rush"
    num_requests: int = Field(default=60, ge=0, le=2000)
    duration_s: float = Field(default=240.0, ge=0.0, le=86400.0)
    enable_idle_parking: bool = True
    enable_door_sensor: bool = False
    routing_mode: str = "auto"


class BenchmarkRequest(BaseModel):
    config_name: Optional[str] = "example.config.json"
    config_json: Optional[Any] = None
    strict: bool = True
    requests_name: Optional[str] = None
    requests_csv: Optional[str] = None
    scenario: str = "morning_rush"
    multi_scenario: bool = False
    scenarios: Optional[list[str]] = None
    num_requests: int = Field(default=100, ge=1, le=2000)
    duration_s: float = Field(default=300.0, ge=1.0, le=86400.0)
    algorithms: list[str] = Field(default_factory=lambda: list(DEFAULT_ALGORITHMS))
    enable_idle_parking: bool = False
    enable_door_sensor: bool = False
    routing_mode: str = "auto"
    algo_params: Optional[dict[str, Any]] = None


class ValidateRequest(BaseModel):
    config_json: Any
    strict: bool = True
    requests_csv: Optional[str] = None
    output_csv: Optional[str] = None


def create_app() -> FastAPI:
    app = FastAPI(title="Smart Elevator Allocation System", version="1.0.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    @app.get("/")
    async def index():
        idx = WEB_DIR / "index.html"
        if not idx.exists():
            raise HTTPException(status_code=404, detail="web/index.html not found")
        return FileResponse(str(idx))

    @app.get("/api/health")
    async def health():
        return {"status": "ok", "scenarios": list(SCENARIOS), "algorithms": list(DEFAULT_ALGORITHMS)}

    @app.get("/api/datasets")
    async def datasets():
        configs, req_csvs, out_csvs, traces = [], [], [], []
        if DATA_DIR.exists():
            for p in sorted(DATA_DIR.iterdir()):
                if not p.is_file():
                    continue
                name = p.name
                if name.endswith(".json") and name != "algo_config.json":
                    configs.append({"name": name, "contract_valid": ConfigLoader.is_contract_valid(str(p))})
                elif name.endswith(".csv"):
                    first = p.read_text(encoding="utf-8-sig").splitlines()[:1]
                    hdr = first[0].strip() if first else ""
                    if "event" in hdr:
                        out_csvs.append(name)
                    else:
                        req_csvs.append(name)
                elif name.endswith(".jsonl"):
                    traces.append(name)
        return {
            "configs": configs,
            "requests": req_csvs,
            "outputs": out_csvs,
            "traces": traces,
            "scenarios": list(SCENARIOS),
        }

    @app.post("/api/validate")
    async def validate(body: ValidateRequest):
        try:
            raw = ConfigLoader.read_json(body.config_json)
        except Exception as exc:  # noqa: BLE001
            return {"valid": False, "errors": [f"Invalid JSON: {exc}"]}
        strict_errs = ContractValidator.config_errors(raw)
        try:
            cfg = ConfigLoader.load(raw, strict=body.strict)
        except ContractError as exc:
            return {"valid": False, "strict_errors": strict_errs, "errors": exc.errors}
        req_errs: list[str] = []
        out_errs: list[str] = []
        reqs: list[Request] = []
        if body.requests_csv:
            try:
                reqs = read_requests_csv(body.requests_csv)
                req_errs = ContractValidator.request_errors(reqs, cfg)
            except ContractError as exc:
                req_errs = exc.errors
        if body.output_csv:
            try:
                hdr, rows = read_output_csv(body.output_csv)
                out_errs = ContractValidator.output_errors(rows, reqs, cfg, header=hdr) if reqs else []
            except Exception as exc:  # noqa: BLE001
                out_errs = [str(exc)]
        return {
            "valid": not req_errs and not out_errs,
            "contract_strict_valid": not strict_errs,
            "strict_errors": strict_errs,
            "request_errors": req_errs,
            "output_errors": out_errs,
            "building": _building_summary(cfg),
        }

    @app.post("/api/replay/load")
    async def replay_load(body: ReplayRequest):
        cfg = _load_config_from_payload(body.config_name, body.config_json, strict=body.strict)
        trace_data: Optional[list[dict[str, Any]]] = None
        if body.trace_jsonl:
            trace_data = read_trace_jsonl(body.trace_jsonl)
        elif body.trace_name:
            trace_data = read_trace_jsonl(str(_safe_data_path(body.trace_name)))

        if body.output_csv is not None:
            _hdr, rows = read_output_csv(body.output_csv)
        elif body.output_name:
            _hdr, rows = read_output_csv(str(_safe_data_path(body.output_name)))
        else:
            # Generate and simulate right away with full kinematic trace
            reqs = RequestGenerator(cfg).generate(
                num_requests=body.num_requests,
                duration_s=body.duration_s,
                scenario=body.scenario,
            )
            alloc = make_allocator(body.algorithm)
            sim = DESSimulator(
                cfg,
                alloc,
                reqs,
                enable_idle_parking=body.enable_idle_parking,
                enable_door_sensor=body.enable_door_sensor,
                record_trace=True,
                routing_mode=body.routing_mode,
            )
            res = sim.run()
            rows = res.output_rows
            trace_data = res.trace

        return reconstruct_replay_timeline(cfg, rows, trace_data)

    @app.post("/api/benchmark")
    async def benchmark(body: BenchmarkRequest):
        cfg = _load_config_from_payload(body.config_name, body.config_json, strict=body.strict)
        try:
            params = AlgoParams.from_dict(body.algo_params) if body.algo_params else AlgoParams()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            if body.multi_scenario:
                scs = body.scenarios or list(DEFAULT_SCENARIOS)
                report = run_multi_scenario_benchmark(
                    cfg,
                    scenarios=scs,
                    num_requests=body.num_requests,
                    duration_s=body.duration_s,
                    algorithms=body.algorithms,
                    algo_params=params,
                    enable_idle_parking=body.enable_idle_parking,
                    enable_door_sensor=body.enable_door_sensor,
                    routing_mode=body.routing_mode,
                )
            else:
                if body.requests_csv is not None:
                    reqs = read_requests_csv(body.requests_csv)
                    label = "uploaded_csv"
                elif body.requests_name:
                    reqs = read_requests_csv(str(_safe_data_path(body.requests_name)))
                    label = body.requests_name
                else:
                    reqs = RequestGenerator(cfg).generate(
                        num_requests=body.num_requests,
                        duration_s=body.duration_s,
                        scenario=body.scenario,
                    )
                    label = RequestGenerator(cfg).resolve_scenario(body.scenario)
                errs = ContractValidator.request_errors(reqs, cfg, check_sorted=False)
                if errs:
                    raise HTTPException(status_code=400, detail="; ".join(errs[:5]))
                report = run_benchmark_on_requests(
                    cfg,
                    reqs,
                    algorithms=body.algorithms,
                    algo_params=params,
                    enable_idle_parking=body.enable_idle_parking,
                    enable_door_sensor=body.enable_door_sensor,
                    routing_mode=body.routing_mode,
                    scenario_label=label,
                )
        except (ValueError, ContractError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        report["markdown"] = format_benchmark_markdown(report)
        return report

    @app.websocket("/ws/live")
    async def ws_live(websocket: WebSocket):
        await websocket.accept()
        sim: Optional[DESSimulator] = None
        transport = None
        running = False
        paused = False
        speed = 2.0
        injected_counter = 0
        last_tick = time.monotonic()

        def _cleanup_transport():
            nonlocal transport
            if transport is not None:
                try:
                    transport.disconnect()
                except Exception:  # noqa: BLE001
                    pass
                transport = None

        async def _send_state(notice: Optional[str] = None):
            if sim is None:
                return
            payload = {"type": "state", "paused": paused, "speed": speed, "snapshot": sim.snapshot()}
            if notice:
                payload["notice"] = notice
            await websocket.send_json(payload)

        cmd_queue: asyncio.Queue[Optional[dict[str, Any]]] = asyncio.Queue()

        async def _reader():
            try:
                while True:
                    raw_msg = await websocket.receive_text()
                    await cmd_queue.put(json.loads(raw_msg))
            except WebSocketDisconnect:
                await cmd_queue.put(None)
            except Exception as exc:  # noqa: BLE001
                await cmd_queue.put({"action": "__err__", "message": str(exc)})

        reader_task = asyncio.create_task(_reader())
        try:
            while True:
                timeout = 0.05 if (sim is not None and running and not paused) else None
                try:
                    if timeout is None:
                        msg = await cmd_queue.get()
                    else:
                        msg = await asyncio.wait_for(cmd_queue.get(), timeout=timeout)
                except asyncio.TimeoutError:
                    msg = {}
                if msg is None:
                    break

                if msg:
                    action = msg.get("action")
                    if action == "__err__":
                        await websocket.send_json({"type": "error", "message": msg["message"]})
                        continue
                    if action == "start":
                        _cleanup_transport()
                        try:
                            cfg = _load_config_from_payload(
                                msg.get("config_name"),
                                msg.get("config_json"),
                                strict=bool(msg.get("strict", True)),
                            )
                            alloc_name = str(msg.get("allocator", "smart")).lower()
                            params_dict = msg.get("algo_params")
                            params = AlgoParams.from_dict(params_dict) if params_dict else AlgoParams()
                            if alloc_name in ("esp32_wifi", "esp32_ble"):
                                from pc.transport import (
                                    BLETransport,
                                    ESP32ProxyAllocator,
                                    WiFiHttpTransport,
                                )

                                if alloc_name == "esp32_wifi":
                                    url = str(msg.get("esp32_url") or "http://192.168.4.1:8080")
                                    transport = WiFiHttpTransport(url)
                                else:
                                    addr = msg.get("esp32_ble_address") or None
                                    name = msg.get("esp32_ble_name") or "SmartElevatorESP32"
                                    transport = BLETransport(address=addr, device_name=name)
                                transport.connect()
                                allocator = ESP32ProxyAllocator(transport, params=params)
                            else:
                                allocator = make_allocator(alloc_name, params=params)

                            if msg.get("requests_csv"):
                                reqs = read_requests_csv(msg["requests_csv"])
                            elif msg.get("requests_name"):
                                reqs = read_requests_csv(str(_safe_data_path(msg["requests_name"])))
                            else:
                                reqs = RequestGenerator(cfg).generate(
                                    num_requests=int(msg.get("num_requests", 60)),
                                    duration_s=float(msg.get("duration_s", 240.0)),
                                    scenario=str(msg.get("scenario", "morning_rush")),
                                )
                            sim = DESSimulator(
                                cfg,
                                allocator,
                                reqs,
                                enable_idle_parking=bool(msg.get("enable_idle_parking", True)),
                                enable_door_sensor=bool(msg.get("enable_door_sensor", False)),
                                routing_mode=str(msg.get("routing_mode", "auto")),
                            )
                            speed = max(0.1, min(100.0, float(msg.get("speed", 2.0))))
                            paused = bool(msg.get("start_paused", False))
                            running = True
                            injected_counter = 0
                            last_tick = time.monotonic()
                            await websocket.send_json(
                                {
                                    "type": "started",
                                    "building": _building_summary(cfg),
                                    "num_requests": len(reqs),
                                    "allocator": alloc_name,
                                }
                            )
                            await _send_state("Simulation started")
                        except Exception as exc:  # noqa: BLE001
                            _cleanup_transport()
                            await websocket.send_json({"type": "error", "message": str(exc)})
                    elif action == "pause":
                        paused = True
                        await _send_state("Paused")
                    elif action == "resume":
                        paused = False
                        last_tick = time.monotonic()
                        await _send_state("Resumed")
                    elif action == "speed":
                        speed = max(0.1, min(100.0, float(msg.get("value", 1.0))))
                        await _send_state()
                    elif action == "step" and sim is not None:
                        ev = sim.step()
                        await _send_state(f"Stepped: {ev[1]} @ {ev[0]:.2f}s" if ev else "Finished")
                        if not sim.has_pending_events():
                            running = False
                            await websocket.send_json(
                                {
                                    "type": "finished",
                                    "output_csv": output_rows_to_csv_text(sim.output_rows),
                                    "snapshot": sim.snapshot(),
                                }
                            )
                    elif action == "block_door" and sim is not None:
                        eid = str(msg.get("elevator_id", ""))
                        dur = float(msg.get("duration_s", 8.0))
                        try:
                            info = sim.block_door(eid, duration_s=dur)
                            await _send_state(
                                f"Door obstruction on {eid} ({info['mode']}, {dur:.1f}s) — ElevatorState synced"
                            )
                        except ValueError as exc:
                            await websocket.send_json({"type": "error", "message": str(exc)})
                    elif action == "inject_call" and sim is not None:
                        try:
                            injected_counter += 1
                            req = Request(
                                f"LIVE{injected_counter}",
                                round(sim.now, 3),
                                int(msg["src"]),
                                int(msg["dst"]),
                            )
                            sim.add_request(req, validate=True)
                            running = True
                            if paused:
                                sim.step()
                            await _send_state(f"Injected {req.request_id}: {req.src} → {req.dst}")
                        except Exception as exc:  # noqa: BLE001
                            await websocket.send_json({"type": "error", "message": str(exc)})
                    elif action == "stop":
                        running = False
                        paused = True
                        _cleanup_transport()
                        if sim is not None:
                            await websocket.send_json(
                                {
                                    "type": "finished",
                                    "output_csv": output_rows_to_csv_text(sim.output_rows),
                                    "snapshot": sim.snapshot(),
                                }
                            )

                if sim is not None and running and not paused:
                    now_mono = time.monotonic()
                    dt = min(0.15, max(0.01, now_mono - last_tick))
                    last_tick = now_mono
                    try:
                        sim.advance_to(sim.now + dt * speed)
                    except Exception as exc:  # noqa: BLE001
                        running = False
                        await websocket.send_json({"type": "error", "message": str(exc)})
                        continue
                    await _send_state()
                    if not sim.has_pending_events():
                        running = False
                        await websocket.send_json(
                            {
                                "type": "finished",
                                "output_csv": output_rows_to_csv_text(sim.output_rows),
                                "snapshot": sim.snapshot(),
                            }
                        )
        except WebSocketDisconnect:
            pass
        finally:
            reader_task.cancel()
            try:
                await reader_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            _cleanup_transport()

    return app


app = create_app()
