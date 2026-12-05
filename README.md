# 🏢 Smart Elevator Allocation System (End-to-End)

**Real-Time Online Destination Dispatch • Python Simulator & GUI • Wireless ESP32 Controller**

> **New to elevator algorithms or software engineering?**
> This document is written from the ground up. Every concept—from *Destination Dispatch* to *kinematics* and *anti-starvation fairness*—is explained in plain English before diving into the math and architecture.

---

## 📑 Table of Contents

1. [What Is This Project?](#1-what-is-this-project)
2. [Why Traditional Elevators Are Slow — And How We Fix It](#2-why-traditional-elevators-are-slow--and-how-we-fix-it)
3. [Key System Features](#3-key-system-features)
4. [How the Smart Algorithm Works](#4-how-the-smart-algorithm-works)
5. [Physics, Doors & Real-Time Sensors](#5-physics-doors--real-time-sensors)
6. [System Architecture (Python PC + ESP32)](#6-system-architecture-python-pc--esp32)
7. [Standardized Contract & Data Formats](#7-standardized-contract--data-formats)
8. [Repository Structure](#8-repository-structure)
9. [Quickstart & CLI](#9-quickstart--cli)
10. [Project Roadmap & Progress](#10-project-roadmap--progress)
11. [Project Documentation](#11-project-documentation)

---

## 1. What Is This Project?

Imagine a busy 20-story office building at 9:00 AM with basement parking and express elevators. Dozens of people arrive at the lobby at the same time, heading to different floors. If elevators make poor decisions—stopping on every single floor, sending empty cars to the wrong places, or leaving a lone passenger waiting on floor 14 forever—everyone loses time.

This project designs and builds a complete **smart brain** for a multi-elevator building from scratch:

* **Works for any building and any fleet size ($M \ge 1$):** Supports negative basement floors (e.g., `-2`), express elevators that skip floors (e.g., `[0, 10..20]`), mixed speeds/capacities, and any number of elevators loaded dynamically from JSON.
* **Strict Real-Time (*Online*) Decisions:** Just like in the real world, the system cannot see the future—it immediately returns an elevator assignment the moment a passenger makes a request.
* **Runs in Python and on Real Hardware (ESP32):** We simulate the entire building visually in **Python**, and we also run the exact same stateful allocation brain on a wireless **ESP32 microcontroller** communicating with the PC over **WiFi** or **Bluetooth (BLE)**.

---

## 2. Why Traditional Elevators Are Slow — And How We Fix It

| Approach | How Passengers Request a Ride | What Happens Inside the Building |
| :--- | :--- | :--- |
| **Classic ("Up / Down")** | Passenger presses `UP` or `DOWN` in the hallway. | The elevator has **no idea** where anyone is going until they step inside. Six people going to six different floors crowd into one car, causing six separate stops. |
| **Destination Dispatch (Ours)** | Passenger enters their **target floor** on a hallway keypad *before* boarding. | The system immediately replies: *"Please take Elevator E2."* It groups passengers heading to the **same or nearby floors** into the same car, drastically reducing unnecessary stops and total trip time (`DROPOFF - ASSIGN`). |

---

## 3. Key System Features

* **100% Class-Contract Compliant (+ Flexible Fallback Mode):** Strictly validates and executes any peer `config.json` adhering to `elevator-contract.schema.json`, while also supporting a flexible fallback mode for external JSON files.
* **Compact `FloorSet` (Single Offset Array):** Represents both contiguous floor ranges and non-contiguous express shafts using a single boolean array indexed by `floor - min_floor`—giving $O(1)$ lookup with minimal RAM on the ESP32.
* **Group Efficiency + Individual Fairness:** Naturally consolidates passengers heading to identical or nearby floors while mathematically guaranteeing that lone passengers never starve (*anti-starvation*).
* **Floor-Distance Equality:** Treats a 2-floor ride and a 40-floor ride with equal fairness by penalizing **excess delay ($D_i$)** rather than raw travel time ($W_i$).
* **Dynamic Hotspot Adaptation (*Soft Dedication*):** Detects localized congestion (e.g., a conference on floor 12 or morning lobby rush) and softly dedicates elevator(s) to that zone—while always ensuring floors with no other service remain covered.
* **Smart Idle Parking:** Idle elevators reposition to cover their served floor range evenly (or wait directly at an active hotspot), always snapping to a valid floor in their `FloorSet`.
* **Exact Kinematics & Optional Door Obstruction Sensor:** Implements trapezoidal/triangular acceleration physics, seeded per-passenger boarding times, and an optional real-time door obstruction sensor (`enable_door_sensor`) that syncs delays back to the allocator via `ElevatorState`.

---

## 4. How the Smart Algorithm Works

The allocation engine is a **Stateful, Strict-Online** dispatcher. When a `Request` (`request_id, time_s, src, dst`) arrives, it immediately returns a final `Response` (`request_id, elevator_id`) in $O(M \cdot s)$ time (where $M$ is the number of elevators and $s$ is the number of open stops):

### Step 1 — Legal Elevator Filtering
Filter the fleet to include only elevators whose `FloorSet` serves **both** `src` and `dst`.

### Step 2 — Global Cost Minimization ($\arg\min$ Across All Eligible Cars)
For every eligible elevator $e_j$, the engine simulates inserting `(src, dst)` into its internal **SCAN / LOOK** route (monotonic sweeps—no "yo-yo" rides, $O(s)$ evaluation) and computes a composite marginal score:

$$\text{Score}(e_j, r) = \underbrace{\Delta J_{passengers}(e_j, r)}_{\text{Added passenger delay \& fairness}} + \underbrace{\gamma\bigl(\rho(t)\bigr) \cdot \Delta \text{BusyTime}(e_j, r)}_{\text{Load-adaptive elevator resource cost}} + \underbrace{P_{zone}(e_j, r)}_{\text{Hotspot zone penalty}}$$

1. **Passenger Delay & Floor Fairness ($\Delta J_{passengers}$):**
   Measures the added "pain" to both the new passenger and all passengers already assigned to $e_j$. For each passenger $i$:

   $$J_{pass}(i) = (D_i)^{\alpha} + M_{SLA} \cdot \max\bigl(0,\; w_{wait, i} - T_{max}\bigr)$$

   * **Excess Delay ($D_i = W_i - T_{direct, i}$):** Subtracts the unavoidable direct non-stop ride time from total trip time ($W_i = T_{dropoff} - T_{assign}$), ensuring equal priority regardless of trip length.
   * **Convex Exponent ($\alpha > 1$, e.g., $1.5$):** Makes every additional second of delay hurt progressively more, naturally preventing starvation.
   * **Emergency Ceiling ($T_{max}$ & $M_{SLA}$):** If hallway waiting time $w_{wait, i}$ exceeds $T_{max}$ (e.g., $60\text{s}$), a large emergency penalty $M_{SLA} > C_{zone}$ triggers immediately.

2. **Load-Adaptive Resource Cost ($\gamma(\rho(t)) \cdot \Delta \text{BusyTime}$):**
   $\Delta \text{BusyTime}$ is the extra operating time added to elevator $e_j$ (near zero if stopping at an already-scheduled floor; high if waking an idle car). Its weight scales dynamically with current building utilization $\rho(t) \in [0, 1]$:

   $$\gamma\bigl(\rho(t)\bigr) = \gamma_{min} + (\gamma_{max} - \gamma_{min}) \cdot \rho(t)$$

   * **Quiet building ($\rho \approx 0$):** Fast, direct VIP service.
   * **Rush hour ($\rho \to 1$):** Aggressive grouping of identical/nearby destinations.

3. **Dynamic Hotspot Detection & Soft Dedication ($P_{zone}$):**
   When $M \ge 2$ and a sliding window detects floor congestion, up to $M - 1$ cars are softly dedicated to the hotspot ($P_{zone} = 0$ inside the hotspot, $P_{zone} = C_{zone}$ outside). The penalty is applied **only** if at least one other eligible elevator can serve the request, and $M_{SLA} > C_{zone}$ allows dedicated cars to assist during starvation emergencies.

### Step 3 — Segment-Level Capacity & Full-Car Handling
Capacity (`max_persons` and `max_weight_kg` / `load_kg`) is checked **per route segment** along each car's projected SCAN/LOOK path. If all cars are currently full, the request is scheduled for the earliest future segment after passengers disembark. If a car still arrives physically full during simulation, the passenger submits a new request with a new `request_id` per the contract.

### Step 4 — Smart Idle Parking
After a brief cooldown in `IDLE`, hotspot cars park at the center of their zone (or at the congested origin floor), while general-purpose idle cars ($M_{gen}$) spread evenly across the building's floor range, snapped to the nearest legal floor in each car's `FloorSet`.

---

## 5. Physics, Doors & Real-Time Sensors

* **Kinematics (`MotionModel` Interface):** Implements the exact contract physics using `max_speed_floors_per_s` ($v$) and `acceleration_floors_per_s2` ($a$), with critical distance $d_{crit} = \frac{v^2}{a}$:
  * **Long trip ($d \ge d_{crit}$, Trapezoidal):** $T_{move}(d) = \frac{d}{v} + \frac{v}{a}$
  * **Short trip ($d < d_{crit}$, Triangular):** $T_{move}(d) = 2\sqrt{\frac{d}{a}}$
  * *(A linear fallback motion model is also supported behind `MotionModel` for non-contract JSON files).*
* **Doors & Boarding:** Follows `door_open_s` + seeded normal `boarding_time_s` (`mean`, `std`, `min`) per boarding/alighting passenger + `door_close_s`. In **Flexible Mode** (external JSONs missing door fields), a default `10.0s` door stop duration is applied.
* **Door Obstruction Sensor (`enable_door_sensor`):** Disabled by default for strict seeded contract runs; when enabled, models real-time door blockages (`isDoorBlocked`) that delay departure and send `ElevatorState` updates so the allocator routes new calls to unobstructed cars.

---

## 6. System Architecture (Python PC + ESP32)

The simulator is strictly decoupled from the allocation brain via a single Python `ElevatorAllocator` interface matching the class contract:

```text
+-------------------------------------------------------------------+
|                     PYTHON PC SIMULATION SUITE                    |
|                                                                   |
|  [ config.json ] ---> [ Request Generator ] ---> requests.csv     |
|         |                                               |         |
|         v                                               v         |
|  +-------------------------------------------+     +-----------+  |
|  |         Physical Building Simulator       | --> |  Live GUI |  |
|  |  (Kinematics, Capacity, Door Sensors)     |     +-----------+  |
|  +-------------------------------------------+                    |
|                |                      |                           |
|                | init / allocate /    v                           |
|                | on_state_update   [ output.csv Exporter ]        |
|                v                                                  |
|  +-------------------------------------------+                    |
|  |        ElevatorAllocator Interface        |                    |
|  +-------------------------------------------+                    |
|         |                             |                           |
|         v (Local Mode)                v (Hardware-in-the-Loop)    |
|  +-----------------------+     +------------------------+         |
|  | Local Allocators      |     | ESP32 Wireless Bridge  |         |
|  | - SmartAllocator      |     | (WiFi HTTP/TCP or BLE) |         |
|  | - Classic SCAN        |     +------------------------+         |
|  | - Baseline FCFS       |                  |                     |
|  +-----------------------+                  | JSON over WiFi/BLE  |
+---------------------------------------------|---------------------+
                                              | SimulationConfig /
                                              | Request / ElevatorState
                                              | <--- Response
                                              v
                       +--------------------------------------+
                       |        ESP32 Microcontroller         |
                       |   [ Stateful Allocation Firmware ]   |
                       +--------------------------------------+
```

---

## 7. Standardized Contract & Data Formats

* **`config.json` (Class Contract):** Strictly validated against `elevator-contract.schema.json` (`additionalProperties: false`). Algorithm hyperparameters (`alpha`, `gamma`, `t_max`, `c_zone`) live in a separate optional `algo_config.json` (with built-in defaults) so any peer `config.json` runs out of the box.
* **Input (`requests.csv`):**
  ```csv
  request_id,time_s,src,dst
  R1,3.10,0,7
  R2,9.85,0,12
  ```
* **Output (`output.csv`):** Three rows per request (`ASSIGN`, `PICKUP`, `DROPOFF`), matching the input columns plus `elevator_id`, `event`, and `floor`:
  ```csv
  request_id,time_s,src,dst,elevator_id,event,floor
  R1,3.10,0,7,E1,ASSIGN,0
  R1,5.10,0,7,E1,PICKUP,0
  R1,22.22,0,7,E1,DROPOFF,7
  ```

---

## 8. Repository Structure

```text
Ex3/
├── shared/                              # Pure Python (MicroPython-compatible: math/json only, __slots__)
│   ├── __init__.py
│   ├── models.py                        # FloorSet (offset array), ElevatorSpec, BuildingConfig, SimulationConfig, Request, Response, ElevatorState
│   ├── physics.py                       # MotionModel, KinematicMotionModel, SimpleLinearMotionModel
│   └── allocator.py                     # AlgoParams, LOOK discipline, InternalElevatorTracker, HotspotDetector, Smart/FCFS/SCAN allocators
├── pc/                                  # PC-only Python 3 modules
│   ├── __init__.py
│   ├── config_loader.py                 # Strict (Schema + 8 rules) & Flexible fallback loader + CSV I/O
│   ├── generator.py                     # Seeded, metadata-aware Poisson RequestGenerator
│   ├── simulator.py                     # DES Simulator (heapq), Smart Event-Driven sync, door sensor, full-car retry
│   ├── transport.py                     # WiFiHttpTransport, BLETransport (bleak + chunking), LoopbackTransport, ESP32ProxyAllocator
│   ├── benchmark.py                     # Multi-scenario benchmark runner (Smart vs SCAN vs FCFS)
│   ├── web_server.py                    # FastAPI backend (Replay REST, Live WebSocket, Benchmark API)
│   └── cli.py                           # Unified CLI (generate, simulate, benchmark, validate, serve-ui, esp-mock)
├── esp32/                               # MicroPython firmware (deploy together with shared/)
│   ├── esp_config.py                    # Boot MODE = "WIFI" | "BLE", WiFi/BLE settings, command dispatcher
│   ├── wifi_server.py                   # Lightweight socket HTTP server (/init, /allocate, /state, /parking, /health)
│   ├── ble_server.py                    # BLE GATT server with \n-delimited MTU chunking/reassembly
│   └── main.py                          # Single-stack boot selector connecting transport to SmartElevatorAllocator
├── web/                                 # Zero-dependency HTML5 Canvas Dashboard
│   ├── index.html
│   ├── styles.css
│   └── app.js                           # Live WebSocket + Replay scrubber + Benchmark charts + Block Door control
├── data/                                # Sample configs, algo_config.json, generated workloads & reports
├── tests/                               # Comprehensive pytest suite (106 tests)
├── docs/
│   ├── SRS.md                           # Software Requirements Specification
│   ├── SOW.md                           # Statement of Work & Milestones
│   ├── CONTRACT.md                      # Shared class JSON/CSV contract
│   ├── elevator-contract.schema.json    # JSON Schema (draft 2020-12)
│   ├── architecture.md                  # HLD, LLD, Mermaid UML & sequence diagrams, pseudocode
│   ├── testing_strategy.md              # Automated test pyramid, invariants & ESP32 HIL checklist
│   └── final_report.md                  # Measured benchmark results & conclusions
├── pytest.ini
├── requirements.txt
└── README.md
```

---

## 9. Quickstart & CLI

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Generate a seeded, contract-valid workload
python -m pc.cli generate -c data/example.config.json -o data/requests_morning.csv -n 120 -d 360 -s morning_rush

# 3. Run the DES simulator (Smart, SCAN, FCFS, esp32_wifi, esp32_ble, or esp32_loopback)
python -m pc.cli simulate -c data/example.config.json -r data/requests_morning.csv -o data/output_smart.csv -t data/trace_smart.jsonl -a smart --idle-parking

# 4. Validate any peer config.json / CSV (add --flexible for non-contract JSON)
python -m pc.cli validate -c data/example.config.json -r data/requests_morning.csv -o data/output_smart.csv

# 5. Run the multi-scenario benchmark suite
python -m pc.cli benchmark -c data/example.config.json --all-scenarios -n 120 -d 360 --idle-parking

# 6. Launch the Hybrid Web UI (Live WebSocket, Replay & Benchmark Charts)
python -m pc.cli serve-ui --host 127.0.0.1 --port 8000
# Open http://127.0.0.1:8000

# 7. Run automated tests
pytest
```

### ESP32 MicroPython Deployment (WiFi or BLE)

1. Flash MicroPython onto the ESP32 and copy both `shared/` and the files inside `esp32/` (`esp_config.py`, `wifi_server.py`, `ble_server.py`, `main.py`) to the ESP32 root filesystem.
2. In `esp_config.py`, set `MODE = "WIFI"` (with your `WIFI_SSID` / `WIFI_PASSWORD`, or use the automatic SoftAP fallback `SmartElevator-ESP32`) **or** `MODE = "BLE"`. Only one wireless stack runs per boot to save RAM.
3. Run the PC simulator against the hardware (or test without hardware using `python -m pc.cli esp-mock` or `-a esp32_loopback`):
   ```bash
   python -m pc.cli simulate -c data/example.config.json -a esp32_wifi --esp32-url http://<ESP32_IP>:8080
   python -m pc.cli simulate -c data/example.config.json -a esp32_ble --ble-name SmartElevatorESP32
   ```

---

## 10. Project Roadmap & Progress

* [x] **M1 — Foundation, Mathematical Model & Contract Alignment:** Repository setup, optimization model, `docs/SRS.md`, `docs/SOW.md`, and `docs/CONTRACT.md` + `docs/elevator-contract.schema.json`.
* [x] **M2 — Architecture & OOD:** High-Level Design, Low-Level Design, Mermaid UML & sequence diagrams, and pseudocode (`docs/architecture.md`).
* [x] **M3 — Config Validator & Workload Generator:** Strict JSON Schema + all 8 semantic rules + Flexible fallback mode (`pc/config_loader.py`) and seeded Poisson `requests.csv` generator (`pc/generator.py`).
* [x] **M4 — Simulator, Allocators & GUI:** Exact kinematic DES (`pc/simulator.py`), Smart Event-Driven sync, door obstruction sensor, `SmartElevatorAllocator` + `FCFS`/`SCAN` baselines (`shared/allocator.py`), and Hybrid FastAPI + HTML5 Canvas Web UI (`pc/web_server.py`, `web/`).
* [x] **M5 — Testing & Benchmarking:** `pytest` suite covering unit tests, edge cases, contract invariants, transport chunking, WebSocket live control, and multi-scenario benchmarks (`tests/`, `pc/benchmark.py`).
* [x] **M6 — ESP32 Wireless Integration:** MicroPython-pure `shared/` core + WiFi HTTP & BLE GATT (MTU chunked) firmware (`esp32/`) + PC transports & mock server (`pc/transport.py`).
* [x] **M7 — Final Analysis:** Multi-scenario benchmark report, brain-only ablation, and engineering conclusions (`docs/final_report.md`).

---

## 11. Project Documentation

* 📄 [**Software Requirements Specification (`docs/SRS.md`)**](docs/SRS.md) — Functional & non-functional requirements, kinematics, and contract compliance.
* 📄 [**Statement of Work (`docs/SOW.md`)**](docs/SOW.md) — Scope, milestones, acceptance criteria, and risk mitigation plan.
* 📄 [**Shared Class Contract (`docs/CONTRACT.md`)**](docs/CONTRACT.md) — JSON Schema, 8 validation rules, protocol messages, CSV formats, and Flexible mode.
* 📄 [**System Architecture (`docs/architecture.md`)**](docs/architecture.md) — Formal optimization model, HLD, LLD, Mermaid UML/sequence diagrams, pseudocode, and full public API table.
* 📄 [**Testing Strategy (`docs/testing_strategy.md`)**](docs/testing_strategy.md) — Automated test pyramid, output invariants, and ESP32 HIL verification checklist.
* 📄 [**Final Results Report (`docs/final_report.md`)**](docs/final_report.md) — Quantitative benchmark results (`SMART` vs `SCAN` vs `FCFS`) and conclusions.
