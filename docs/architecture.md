# System Architecture — High-Level & Low-Level Design (HLD / LLD)

## 0. Formal Optimization Problem Definition

Given a building with floor set $F \subset \mathbb{Z}$ and a heterogeneous fleet of $M \ge 1$ elevators $E = \{e_1, \dots, e_M\}$ (each defined by served floors $F_j \subseteq F$, initial floor $f_{j,0} \in F_j$, max speed $v_j$, symmetric acceleration $a_j$, door open/close times, boarding distribution, person capacity $C_j$, and weight capacity $Q_j$):

A sequence of single-passenger ($p_i = 1$) calls arrives **online** over time:
$$r_i = (\text{id}_i,\; t_i,\; \text{src}_i,\; \text{dst}_i), \quad \text{src}_i \ne \text{dst}_i, \quad 0 \le t_1 \le t_2 \le \dots$$

- **Decision Variable (Online & Immutable):** At instant $t_i$, knowing *only* $\{r_1, \dots, r_i\}$ and observed `ElevatorState` snapshots, choose $x_i \in E_{\text{feasible}}(r_i) = \{e_j \in E \mid \text{src}_i \in F_j \land \text{dst}_i \in F_j\}$. Once returned, $x_i$ cannot be revoked (unless the car arrives physically full, in which case a new retry call is emitted).
- **Primary Objective:** Minimize total passenger system time across all $N$ requests:
  $$\min \sum_{i=1}^{N} W_i, \qquad W_i = T_{\text{DROPOFF}, i} - t_i$$
- **Secondary Objectives (Fairness & Anti-Starvation):** Equalize delay relative to direct trip time ($D_i = \max(0, W_i - T_{\text{direct}, i})$), bound worst-case hall wait ($w_{\text{wait}, i} = T_{\text{PICKUP}, i} - t_i \le T_{\max}$), and consolidate shared destinations under high load.
- **Constraints:**
  1. *Reachability:* $\text{src}_i, \text{dst}_i \in F_{x_i}$.
  2. *Temporal precedence:* $t_i = T_{\text{ASSIGN}, i} \le T_{\text{PICKUP}, i} < T_{\text{DROPOFF}, i}$.
  3. *Kinematics:* All travel legs satisfy exact symmetric acceleration/speed profiles (`KinematicMotionModel`).
  4. *Capacity (per route segment):* Onboard persons $\le C_j$ and load $\le Q_j$ (an empty car always accepts 1 passenger to avoid deadlock).
  5. *Stop sequencing:* Each elevator follows monotonic SCAN/LOOK sweeps (no yo-yo reversals).
  6. *Embedded complexity budget:* $O(M \cdot s)$ per call to run natively on ESP32 MicroPython.

---

## 1. High-Level Architecture (Monorepo Boundaries)

The codebase enforces a strict **pure-Python shared core (`shared/`)** that runs identically on CPython 3.x (PC) and MicroPython (ESP32), with zero external dependencies and only `math` / `json` imports.

```mermaid
flowchart LR
    subgraph PC["PC Python 3 Suite (pc/ & web/)"]
        CFG["config.json + algo_config.json"] --> LOADER["ConfigLoader & ContractValidator"]
        LOADER --> GEN["RequestGenerator (requests.csv)"]
        LOADER --> SIM["DESSimulator (heapq)"]
        GEN --> SIM
        SIM --> OUT["output.csv & trace.jsonl"]
        SIM <-->|ElevatorAllocator API| LOCAL["Local Allocators\n(Smart / SCAN / FCFS)"]
        SIM <-->|ElevatorAllocator API| PROXY["ESP32ProxyAllocator"]
        SIM <-->|WebSocket / REST| WEB["FastAPI + HTML5 Canvas UI"]
        BENCH["Benchmark Runner"] --> SIM
    end

    subgraph ESP["ESP32 MicroPython (esp32/ + shared/)"]
        BOOT["main.py (MODE = WIFI | BLE)"]
        WIFI["wifi_server.py\n(HTTP socket)"]
        BLE["ble_server.py\n(GATT + MTU chunking)"]
        DISP["esp_config.dispatch_command()"]
        BRAIN["shared.allocator.SmartElevatorAllocator"]
        BOOT --> WIFI
        BOOT --> BLE
        WIFI --> DISP
        BLE --> DISP
        DISP --> BRAIN
    end

    PROXY <-->|WiFi HTTP POST\nor BLE GATT \n-frames| WIFI
    PROXY <-->|180B MTU chunks| BLE
```

---

## 2. Low-Level Design — Core Class Diagram

```mermaid
classDiagram
    class FloorSet {
        +int min_floor
        +int max_floor
        -list~bool~ _served
        +contains(floor) bool
        +all_floors() list~int~
        +nearest_valid_floor(target) int
        +first_at_or_beyond(pos, dir) int
        +is_subset_of(other) bool
    }

    class MotionModel {
        <<interface>>
        +travel_time(distance) float
        +stopping_distance(speed) float
        +plan(p0, u0, target) MotionSegment
        +position_at(start, end, elapsed_s) float
        +can_stop_at(pos, vel, floor) bool
    }
    class KinematicMotionModel {
        +float v
        +float a
        +critical_distance() float
    }
    class SimpleLinearMotionModel {
        +float speed
        +float start_delay_s
        +float stop_delay_s
    }
    MotionModel <|-- KinematicMotionModel
    MotionModel <|-- SimpleLinearMotionModel

    class ElevatorSpec {
        +str id
        +FloorSet floors
        +int initial_floor
        +float max_weight_kg
        +int max_persons
        +MotionModel motion
        +serves(floor) bool
        +serves_pair(src, dst) bool
        +stop_time_estimate(n_in, n_out) float
    }
    ElevatorSpec *-- FloorSet
    ElevatorSpec *-- MotionModel

    class ElevatorAllocator {
        <<interface>>
        +AlgoParams params
        +init(config)
        +allocate(request) Response
        +on_elevator_state_update(state)
        +get_parking_floor(elevator_id, time_s) int
        +order_requests(requests, now) list
    }
    class SmartElevatorAllocator {
        +dict trackers
        +HotspotDetector hotspots
        +dict dedication
        +rho() float
        +gamma(rho) float
    }
    class FCFSAllocator
    class SCANAllocator
    class ESP32ProxyAllocator {
        +ESP32Transport transport
    }
    ElevatorAllocator <|-- SmartElevatorAllocator
    ElevatorAllocator <|-- FCFSAllocator
    ElevatorAllocator <|-- SCANAllocator
    ElevatorAllocator <|-- ESP32ProxyAllocator

    SmartElevatorAllocator *-- InternalElevatorTracker
    SmartElevatorAllocator *-- HotspotDetector

    class ESP32Transport {
        <<interface>>
        +connect()
        +send_command(endpoint, payload) dict
        +disconnect()
    }
    class WiFiHttpTransport
    class BLETransport
    class LoopbackTransport
    ESP32Transport <|-- WiFiHttpTransport
    ESP32Transport <|-- BLETransport
    ESP32Transport <|-- LoopbackTransport
    ESP32ProxyAllocator o-- ESP32Transport

    class DESSimulator {
        +float now
        +dict~str,SimulatedElevator~ elevators
        +step() tuple
        +advance_to(target_time_s) int
        +block_door(elevator_id, duration_s) dict
        +snapshot(t) dict
        +run(output_csv_path, trace_jsonl_path) SimulationResult
    }
    DESSimulator o-- ElevatorAllocator
```

---

## 3. Event-Driven Sync & Wireless Round-Trip Sequence

```mermaid
sequenceDiagram
    participant Sim as DESSimulator (PC)
    participant Proxy as ESP32ProxyAllocator
    participant Tr as WiFi / BLE Transport
    participant ESP as ESP32 SmartElevatorAllocator

    Sim->>Proxy: init(SimulationConfig)
    Proxy->>Tr: POST /init (or chunked BLE frame)
    Tr->>ESP: JSON payload (reassembled on \n)
    ESP-->>Sim: {"ok": true, "elevators": M}

    loop Every CALL_ARRIVAL
        Sim->>Proxy: allocate(Request)
        Proxy->>Tr: /allocate
        Tr->>ESP: Request JSON
        ESP-->>Sim: Response {request_id, elevator_id}
    end

    alt Stop drift > 0.25s OR Idle transition OR Door blocked OR Full car retry
        Sim->>Proxy: on_elevator_state_update(ElevatorState)
        Proxy->>Tr: /state
        Tr->>ESP: Re-anchor InternalElevatorTracker
        ESP-->>Sim: {"ok": true}
    end

    opt enable_idle_parking after idle_cooldown_s
        Sim->>Proxy: get_parking_floor(elevator_id, time_s)
        Proxy->>Tr: /parking
        ESP-->>Sim: {"ok": true, "floor": f_park}
    end
```

---

## 4. `SmartElevatorAllocator.allocate(request)` Pseudocode

```text
1. For each elevator tracker e in trackers:
       e.advance(request.time_s)                // replay motion & expected stops up to t
2. If request is a retry (<base>_retryK):
       remove superseded passenger record from all trackers, preserve original t_orig
3. hotspots.record(request.time_s, src, dst)    // prune entries older than 60s
   update_soft_dedication():                    // M > 1, at most M - 1 dedicated cars
       never dedicate a car if doing so leaves any of its floors with 0 non-dedicated cars
4. feasible = [e for e in elevators if e.floors.contains(src) and e.floors.contains(dst)]
5. rho = count(non-idle trackers) / M
   gamma = gamma_min + (gamma_max - gamma_min) * rho
   t_direct = min(e.motion.travel_time(|dst - src|) for e in feasible)
6. For each e in feasible:
       before = e.plan(extra=None)              // O(s) LOOK rollout with segment capacity
       after  = e.plan(extra=new_pax)           // schedules next sweep if currently full
       dJ     = sum_after(J_pass(i)) - sum_before(J_pass(i))
                where J_pass(i) = max(0, W_i - T_direct_i)^alpha
                                + M_SLA * max(0, wait_i - T_max)
       dBusy  = after.busy_until - before.busy_until
       P_zone = C_zone if (e dedicated to f_hot != src,dst AND another non-dedicated feasible car exists) else 0
       score  = dJ + gamma * dBusy + P_zone
7. Pick e* = argmin(score, dBusy, e.id), insert new_pax into e*, return Response(request.id, e*.id).
```

Complexity per call: **$O(M \cdot s)$**, where $M$ is the fleet size and $s$ is the active stop horizon.

---

## 5. Module Reference

| Path | Responsibility | MicroPython? |
| :--- | :--- | :---: |
| `shared/models.py` | `FloorSet` offset array, `ElevatorSpec`, `BuildingConfig`, `SimulationConfig`, `Request`, `Response`, `ElevatorState` | Yes |
| `shared/physics.py` | `MotionSegment`, `MotionModel`, `KinematicMotionModel`, `SimpleLinearMotionModel` | Yes |
| `shared/allocator.py` | `AlgoParams`, shared LOOK discipline (`look_next_stop`, `serve_stop`), `InternalElevatorTracker`, `HotspotDetector`, `SmartElevatorAllocator`, `FCFSAllocator`, `SCANAllocator` | Yes |
| `pc/config_loader.py` | `CONTRACT_SCHEMA`, `ContractValidator` (8 rules + CSV invariants), `ConfigLoader` (strict + flexible) | PC |
| `pc/generator.py` | Seeded Poisson `RequestGenerator` (6 scenarios, metadata-aware) | PC |
| `pc/simulator.py` | `DESSimulator` (`heapq`), `SimulatedElevator`, Smart Event-Driven sync, door obstruction, full-car retry, `trace.jsonl` | PC |
| `pc/benchmark.py` | Multi-scenario benchmark harness & Markdown/JSON formatter | PC |
| `pc/transport.py` | `WiFiHttpTransport`, `BLETransport` (`bleak` + MTU chunking), `LoopbackTransport`, `ESP32MockHttpServer`, `ESP32ProxyAllocator` | PC |
| `pc/web_server.py` | FastAPI backend (REST Replay, Validation, Benchmark + `/ws/live` WebSocket) | PC |
| `pc/cli.py` | Unified CLI (`generate`, `simulate`, `benchmark`, `validate`, `serve-ui`, `esp-mock`) | PC |
| `esp32/*.py` | Boot selector (`main.py`), config + dispatcher (`esp_config.py`), socket HTTP server (`wifi_server.py`), BLE GATT server (`ble_server.py`) | Yes |
| `web/*` | Zero-dependency HTML5 Canvas dashboard (Live, Replay, Benchmark charts) | Browser |

---

## 6. Detailed Public API Specification (Classes, Methods & Parameters)

| Class (`module`) | Key Public Methods & Parameters | Return Type | Purpose |
| :--- | :--- | :--- | :--- |
| `FloorSet` (`shared.models`) | `from_range(lo: int, hi: int)` / `from_json(obj)` | `FloorSet` | Build offset-array floor set (`idx = floor - min_floor`) |
| | `contains(floor: int)` | `bool` | $O(1)$ floor membership test (supports negative basements & express arrays) |
| | `all_floors()` | `list[int]` | Sorted list of served floors |
| | `nearest_valid_floor(target: float)` | `int` | Closest served floor (tie → lower), used by idle parking |
| | `first_at_or_beyond(pos: float, direction: int)` | `int \| None` | First reachable served floor along direction |
| | `is_subset_of(other: FloorSet)` | `bool` | Contract Rule 2 check |
| `MotionModel` (`shared.physics`) | `travel_time(distance: float)` | `float` | Exact travel duration from rest to rest |
| | `stopping_distance(speed: float)` | `float` | Braking distance $v^2 / (2a)$ (`0` for linear fallback) |
| | `plan(p0: float, u0: float, target: int)` | `MotionSegment` | Plans multi-phase leg from moving or stationary state |
| | `position_at(start_floor, end_floor, elapsed_s)` | `float` | Continuous kinematic position for GUI interpolation |
| | `can_stop_at(pos: float, vel: float, floor: int)` | `bool` | Tests whether a moving car can safely stop at `floor` |
| `ElevatorSpec` (`shared.models`) | `serves(floor: int)` / `serves_pair(src: int, dst: int)` | `bool` | Checks single-floor or trip feasibility |
| | `stop_time_estimate(n_in: int, n_out: int)` | `float` | Expected stop dwell using `boarding_time_s.mean` |
| `BuildingConfig` (`shared.models`) | `get_elevator(elevator_id: str)` | `ElevatorSpec \| None` | $O(1)$ lookup by string ID |
| | `lobby_floor()` | `int` | Metadata lobby floor, falling back to `0` or `min_floor` |
| | `elevators_serving(src: int, dst: int)` | `list[ElevatorSpec]` | All legal candidate cars for a call |
| `ElevatorAllocator` (`shared.allocator`) | `init(config: SimulationConfig)` | `None` | Initialize internal trackers & fleet metadata |
| | `allocate(request: Request)` | `Response` | Strict-online immutable assignment |
| | `on_elevator_state_update(state: ElevatorState)` | `None` | Re-anchor internal model on drift/idle/anomaly |
| | `get_parking_floor(elevator_id: str, time_s: float)` | `int \| None` | Optional idle repositioning floor (contract-safe) |
| | `order_requests(requests: list[Request], now: float)` | `list[Request]` | Tie-break simultaneous requests using aging $1 + \beta(t - t_0)$ |
| `InternalElevatorTracker` (`shared.allocator`) | `advance(t: float)` | `None` | Replay predicted motion/stops up to `t` |
| | `plan(extra: Pax \| None, now: float \| None)` | `PlanResult` | Non-mutating $O(s)$ SCAN/LOOK rollout with segment capacity |
| | `sync(state: ElevatorState)` | `None` | Align position, queue, occupancy, weight & door blockage |
| `HotspotDetector` (`shared.allocator`) | `record(t: float, src: int, dst: int)` / `prune(t: float)` | `None` | Maintain rolling `hotspot_window_s` call log |
| | `hotspots()` | `list[tuple]` | `(floor, count, share)` exceeding `ratio` and `min_calls` |
| `ConfigLoader` (`pc.config_loader`) | `load(source, strict: bool = True)` | `SimulationConfig` | Load strict contract JSON or flexible fallback JSON |
| `ContractValidator` (`pc.config_loader`) | `config_errors(data: dict)` | `list[str]` | JSON Schema + Rules 1–5 & 7 |
| | `request_errors(requests, cfg, check_sorted=True)` | `list[str]` | Rule 6, uniqueness, monotonicity |
| | `response_errors(pairs, cfg)` | `list[str]` | Rule 8 (`elevator_id` exists & serves `(src, dst)`) |
| | `output_errors(rows, requests, cfg, header=None)` | `list[str]` | Exact header, 3 rows per served call, `ASSIGN <= PICKUP < DROPOFF` |
| `RequestGenerator` (`pc.generator`) | `generate(num_requests, duration_s, scenario, hotspot_floor, id_prefix)` | `list[Request]` | Seeded Poisson calls guaranteed to satisfy Rule 6 |
| | `generate_to_csv(path, ...)` | `list[Request]` | Writes sorted contract `requests.csv` |
| `DESSimulator` (`pc.simulator`) | `step()` / `advance_to(target_time_s: float)` | `tuple \| None` / `int` | Incremental stepping for Live WebSocket mode |
| | `block_door(elevator_id: str, duration_s: float)` | `dict` | Injects live door blockage + immediate `ElevatorState` sync |
| | `add_request(request: Request, validate=True)` | `None` | Schedules initial or live-injected passenger call |
| | `snapshot(t: float \| None)` | `dict` | Complete JSON state snapshot for live GUI |
| | `run(output_csv_path, trace_jsonl_path, max_events)` | `SimulationResult` | Batch headless run + CSV/JSONL export + KPIs |
| `ESP32Transport` (`pc.transport`) | `connect()` / `send_command(endpoint: str, payload: dict)` / `disconnect()` | `None` / `dict` / `None` | Abstract wireless bridge (`WiFiHttp`, `BLE`, `Loopback`) |
| `ESP32ProxyAllocator` (`pc.transport`) | Same interface as `ElevatorAllocator` | — | Drop-in remote proxy forwarding JSON commands to ESP32 |
