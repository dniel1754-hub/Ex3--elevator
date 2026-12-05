# Testing & Verification Strategy

This document defines the automated verification strategy for the **Smart Elevator Allocation System**. All tests live under `tests/` and execute with `pytest` (`pytest.ini` configures `testpaths = tests`).

---

## 1. Test Pyramid & Scope

| Layer | Test Module | What Is Verified |
| :--- | :--- | :--- |
| **Core Data Structures & Kinematics** | [`tests/test_models_physics.py`](../tests/test_models_physics.py) | `FloorSet` single offset array (negative basements, express non-contiguous arrays, `nearest_valid_floor`, `first_at_or_beyond`, subset checks, boolean/float rejection); `KinematicMotionModel` trapezoidal vs. triangular boundary $d_{\text{crit}} = v^2/a$, continuity & speed cap of `position_at()`, mid-flight moving re-targeting, `SimpleLinearMotionModel` fallback, JSON round-trips. |
| **Contract Schema & Semantic Rules** | [`tests/test_config_loader.py`](../tests/test_config_loader.py) | Valid `Ariel Tower` config; parity between `CONTRACT_SCHEMA` and `docs/elevator-contract.schema.json`; cross-check against `jsonschema` library; `additionalProperties: false` rejection at every nesting level; **all 8 non-schema contract rules**; Flexible fallback mode (legacy Ariel JSON, 10.0 s default door cycle, linear vs. kinematic detection); `requests.csv` sorting & header validation. |
| **Generator & DES Simulator** | [`tests/test_generator_simulator.py`](../tests/test_generator_simulator.py) | All 6 generator scenarios (`auto`, `uniform`, `morning_rush`, `evening_rush`, `interfloor`, `conference_hotspot`); deterministic seeding; metadata `building_type` inference; split-shaft Rule 6 reachability; 0-request run; DES invariants across `FCFS`/`SCAN`/`Smart`; reproducibility; full-elevator retry (`_retry1`) + immediate `full_car` sync; Smart Event-Driven sync (`drift` & `idle`); stochastic door obstruction sensor; manual `block_door()` diversion; flexible legacy building simulation. |
| **Allocation Brain, Edge Cases & Benchmarks** | [`tests/test_allocator_benchmark.py`](../tests/test_allocator_benchmark.py) | **MicroPython purity AST check** (`shared/` imports restricted strictly to `math`, `json`, `shared.*`); `AlgoParams` validation (`c_zone < m_sla`); fleet sizes $M \in \{1, 2, 10\}$; burst of 50 simultaneous requests; simultaneous aging tie-break ($\beta$); destination group consolidation; convex excess delay fairness ($D_i^\alpha$) & SLA penalty ($T_{\max}$); load-adaptive $\gamma(\rho)$; rolling-window `HotspotDetector`; exclusive-floor safety (never starve floors served by a single car); SLA override of $C_{\text{zone}}$; Idle Parking spacing formula & express snapping; comparative benchmark assertions (`Smart` beats `FCFS` under both default FIFO and apples-to-apples LOOK routing). |
| **Web Server, Replay & Live WebSocket** | [`tests/test_web_server.py`](../tests/test_web_server.py) | Root UI serving, `/api/health`, `/api/datasets`, `/api/validate`, `/api/replay/load` (both exact `trace.jsonl` and pure `output.csv` kinematic reconstruction), `/api/benchmark` (single & multi-scenario), path-traversal security rejection, and `/ws/live` WebSocket (`start`, `block_door` + sync confirmation, `inject_call`, `stop` + CSV export). |
| **Wireless ESP32 Transports & Firmware** | [`tests/test_transport.py`](../tests/test_transport.py) | BLE MTU chunking & `\n`-frame reassembly on large 12-elevator `SimulationConfig` payloads (>2.5 KB split to ≤180 B), multi-frame 3-byte extreme fragmentation, malformed & oversize rejection, `esp32/ble_server.py` `LineReassembler` + `process_raw_line`, `esp32/wifi_server.py` raw socket handler under fragmented `recv()`/`send()`, full DES parity via `LoopbackTransport` and `WiFiHttpTransport` + `ESP32MockHttpServer`, uninitialized `/allocate` error check, syntax compile of all `esp32/*.py`. |
| **Unified CLI Integration** | [`tests/test_cli.py`](../tests/test_cli.py) | End-to-end execution of `generate`, `simulate` (local `smart` + `esp32_loopback` parity), `validate` (strict pass/fail + `--flexible`), and `benchmark --json-out`. |

---

## 2. Universal Output Invariants (`ContractValidator.output_errors`)

Every simulated run is validated against these mandatory invariants:
1. Exact CSV header: `request_id,time_s,src,dst,elevator_id,event,floor`.
2. Every input request is served **exactly once** (either directly or via the terminal ID in its `<id>_retry<k>` chain).
3. Every served request ID has exactly 3 rows (`ASSIGN`, `PICKUP`, `DROPOFF`), all on the same `elevator_id` (immutability).
4. Temporal ordering: $t_{\text{ASSIGN}} \le t_{\text{PICKUP}} < t_{\text{DROPOFF}}$, with initial `ASSIGN` matching the request arrival time.
5. Spatial feasibility: `ASSIGN`/`PICKUP` occur at `src`, `DROPOFF` at `dst`, and the assigned car's `FloorSet` serves both `src` and `dst`.
6. Physical capacity: onboard count never exceeds `max_persons`, and weight never exceeds `max_weight_kg` (for `persons > 1`).

---

## 3. Running the Suite

```bash
# Run all automated tests
pytest -v

# Run a targeted subset (e.g., offline / no loopback sockets)
pytest tests/test_models_physics.py tests/test_config_loader.py tests/test_generator_simulator.py tests/test_allocator_benchmark.py tests/test_cli.py

# Validate any external peer config + CSV files
python -m pc.cli validate -c <config.json> -r <requests.csv> -o <output.csv>
```

---

## 4. Physical Hardware Verification Checklist (When Flashing an ESP32 Board)

Because CI runs without a physical ESP32 connected, firmware protocol logic is tested automatically via `LoopbackTransport`, `ESP32MockHttpServer`, and direct handler tests. Before live hardware demo:
1. Flash MicroPython (v1.20+) and copy `shared/` + `esp32/*.py` to flash root.
2. Check serial REPL confirms `[BOOT] Smart Elevator ESP32 starting in MODE = WIFI` (or `BLE`).
3. Verify `GET http://<ESP32_IP>:8080/health` returns `{"ok": true, "mem_free": ...}` (WiFi) or device advertises `SmartElevatorESP32` (BLE).
4. Run `python -m pc.cli simulate -c data/example.config.json -n 30 -a esp32_wifi --esp32-url http://<ESP32_IP>:8080` and verify `Invariants : OK` and round-trip latency `< 50 ms`.
