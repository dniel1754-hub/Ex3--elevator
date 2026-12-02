# Smart Elevator Allocation System (End-to-End)

An end-to-end **Smart Elevator Control System** built in **Python** (PC Simulator, Workload Generator & GUI) and **ESP32** (Embedded Hardware-in-the-Loop Controller), fully compliant with the standardized class JSON/CSV contract.

> **New to elevator algorithms or software engineering?** This README is written from the ground up—every concept is explained in plain English before diving into the technical details.

---

## Table of Contents
1. [What Is This Project? (Plain-English Overview)](#1-what-is-this-project-plain-english-overview)
2. [Why Traditional Elevators Are Slow — And How We Fix It](#2-why-traditional-elevators-are-slow--and-how-we-fix-it)
3. [Key System Features](#3-key-system-features)
4. [How the Smart Algorithm Works (Step-by-Step)](#4-how-the-smart-algorithm-works-step-by-step)
5. [Physics, Doors & Real-Time Sensors](#5-physics-doors--real-time-sensors)
6. [System Architecture (Python PC + ESP32)](#6-system-architecture-python-pc--esp32)
7. [Standardized Contract & Data Formats](#7-standardized-contract--data-formats)
8. [Planned Repository Structure](#8-planned-repository-structure)
9. [Project Roadmap & Progress](#9-project-roadmap--progress)
10. [Project Documentation](#10-project-documentation)

---

## 1. What Is This Project? (Plain-English Overview)

Imagine a busy 20-story office building at 9:00 AM with basement parking and express elevators. Dozens of people arrive at the lobby at the same time, heading to different floors. If elevators make poor decisions—stopping on every single floor, sending empty cars to the wrong places, or leaving a single person waiting on floor 14 forever—everyone wastes time.

This project designs and builds a complete **smart brain** for a multi-elevator building from scratch:
* **Works for any building and any number of elevators ($M \ge 1$):** Supports negative basement floors, express elevators that skip floors, mixed speeds/capacities, and any fleet size loaded dynamically from JSON.
* **Strict Real-Time (*Online*) Decisions:** Just like in the real world, the system cannot see the future—it immediately assigns an elevator the moment a passenger makes a request.
* **Runs in Python and on Real Hardware (ESP32):** We simulate the entire building visually in Python, and we also run the exact same decision-making brain on a wireless **ESP32 microcontroller** communicating with the PC over WiFi or Bluetooth (BLE).

---

## 2. Why Traditional Elevators Are Slow — And How We Fix It

### The Old Way: "Up / Down" Buttons
In a classic elevator, you only press "Up" or "Down" in the hallway. The elevator has **no idea** where you want to go until you step inside. Six people going to six completely different floors crowd into the same car, forcing six separate stops.

### Our Way: Destination Dispatch (DD)
In a **Destination Dispatch** system, each passenger enters their **target floor** on a hallway keypad *before* boarding. Because the system knows every destination ahead of time, it immediately replies: *"Please take Elevator E2."* This allows the system to **group passengers heading to the same or nearby floors** into the same elevator, cutting down unnecessary stops and minimizing total trip time (`DROPOFF - ASSIGN`).

---

## 3. Key System Features

* **100% Class-Contract Compliant (+ Flexible Mode):** Strictly adheres to the shared JSON schema (`SimulationConfig`, `Request`, `Response`, `ElevatorState`) and CSV formats (`requests.csv`, `output.csv`), while also supporting a flexible fallback mode for external JSON files.
* **Fleet & Topology Agnostic ($M \ge 1$):** Handles basement floors (e.g., `-2`), non-contiguous express elevator floors (e.g., `[0, 10..20]`), and heterogeneous speeds/capacities using a compact **Single Offset Array (`FloorSet`)** ($O(1)$ lookup, ideal for ESP32 RAM).
* **Group Efficiency + Individual Fairness:** Naturally consolidates passengers heading to identical or nearby floors while mathematically guaranteeing that lone passengers never starve (*anti-starvation*).
* **Floor-Distance Equality:** Treats a 2-floor trip and a 40-floor trip with equal fairness by penalizing *excess delay* ($D_i$) rather than raw travel time ($W_i$).
* **Dynamic Hotspot Adaptation (*Soft Dedication*):** Detects localized congestion (e.g., a conference on floor 12 or morning lobby rush) and temporarily dedicates elevator(s) to that zone—while always reserving at least one car for floors that have no other service.
* **Smart Idle Parking:** Idle elevators reposition to cover their served floor range evenly (or wait directly at an active hotspot), always snapping to a valid floor in their `FloorSet`.
* **Realistic Kinematics & Optional Door Obstruction Sensor:** Implements exact trapezoidal/triangular acceleration physics, seeded per-passenger boarding times, and an optional real-time door obstruction sensor (`enable_door_sensor`) that syncs delays back to the allocator via `ElevatorState`.

---

## 4. How the Smart Algorithm Works (Step-by-Step)

The allocation engine is a **Stateful, Strict-Online** dispatcher. When a `Request` (`request_id, time_s, src, dst`) arrives, it immediately returns a final `Response` (`request_id, elevator_id`) in $O(M \cdot s)$ time:

### Step 1: Legal Elevator Filtering
The engine filters the fleet to include only elevators whose `FloorSet` serves **both** `src` and `dst`.

### Step 2: Global Cost Minimization ($\arg\min$ Across All Legal Elevators)
For every eligible elevator $e_j$, the engine simulates inserting `(src, dst)` into its internal **SCAN / LOOK** route (monotonic sweeps—no "yo-yo" rides, $O(s)$ evaluation time) and computes a composite marginal score:

$$\text{Score}(e_j, r) = \underbrace{\Delta J_{passengers}(e_j, r)}_{\text{Added passenger delay \& fairness}} + \underbrace{\gamma\bigl(\rho(t)\bigr) \cdot \Delta \text{BusyTime}(e_j, r)}_{\text{Load-adaptive elevator resource cost}} + \underbrace{P_{zone}(e_j, r)}_{\text{Hotspot zone penalty}}$$

1. **Passenger Delay & Floor Fairness ($\Delta J_{passengers}$):**
   Measures the added "pain" to both the new passenger and all passengers already assigned to $e_j$. For each passenger $i$:
   $$J_{pass}(i) = (D_i)^{\alpha} + M_{SLA} \cdot \max\bigl(0,\; w_{wait, i} - T_{max}\bigr)$$
   * **Excess Delay ($D_i = W_i - T_{direct, i}$):** Subtracts the unavoidable direct non-stop ride time from total trip time ($W_i = T_{dropoff} - T_{assign}$), ensuring equal priority regardless of trip length.
   * **Convex Exponent ($\alpha > 1$, e.g., $1.5$):** Makes every extra second of delay hurt progressively more, naturally preventing starvation.
   * **Emergency Ceiling ($T_{max}$ & $M_{SLA}$):** If hallway waiting time $w_{wait, i}$ exceeds $T_{max}$ (e.g., $60\text{s}$), a large emergency penalty $M_{SLA} > C_{zone}$ triggers immediately.
2. **Load-Adaptive Resource Cost ($\gamma(\rho(t)) \cdot \Delta \text{BusyTime}$):**
   $\Delta \text{BusyTime}$ is the extra operating time added to elevator $e_j$ (minimal if stopping at an already-scheduled floor; high if waking an idle car). Its weight scales with current building utilization $\rho(t) \in [0, 1]$:
   $$\gamma\bigl(\rho(t)\bigr) = \gamma_{min} + (\gamma_{max} - \gamma_{min}) \cdot \rho(t)$$
   * **Quiet building ($\rho \approx 0$):** Fast, direct VIP service.
   * **Rush hour ($\rho \to 1$):** Aggressive grouping of identical/nearby destinations.
3. **Dynamic Hotspot Detection & Soft Dedication ($P_{zone}$):**
   When $M \ge 2$ and a sliding window detects floor congestion, up to $M - 1$ cars are softly dedicated to the hotspot ($P_{zone} = 0$ inside the hotspot, $P_{zone} = C_{zone}$ outside). The penalty is only applied if at least one other eligible elevator can serve the request, and $M_{SLA} > C_{zone}$ allows dedicated cars to assist during starvation emergencies.

### Step 3: Segment-Level Capacity & Full-Car Handling
Capacity (`max_persons` and `max_weight_kg` / `load_kg`) is checked **per route segment** along each car's projected SCAN/LOOK trajectory. If all cars are full right now, the request is scheduled for the earliest future segment after passengers disembark. If a car still arrives physically full in simulation, the passenger issues a new request with a new `request_id` per the contract.

### Step 4: Smart Idle Parking
After a brief cooldown in `IDLE`, hotspot cars park at the center of their zone (or at the congested origin floor), while general-purpose idle cars ($M_{gen}$) spread evenly across the building's floor range, snapped to the nearest legal floor in each car's `FloorSet`.

---

## 5. Physics, Doors & Real-Time Sensors

* **Kinematics (`MotionModel` Interface):** Implements the exact contract physics using `max_speed_floors_per_s` ($v$) and `acceleration_floors_per_s2` ($a$), with critical distance $d_{crit} = \frac{v^2}{a}$:
  * **Long trip ($d \ge d_{crit}$, Trapezoidal):** $T_{move}(d) = \frac{d}{v} + \frac{v}{a}$
  * **Short trip ($d < d_{crit}$, Triangular):** $T_{move}(d) = 2\sqrt{\frac{d}{a}}$
  * *(A fallback linear motion model is also supported behind the `MotionModel` interface for non-contract JSON files).*
* **Doors & Boarding:** Follows `door_open_s` + seeded normal `boarding_time_s` (`mean`, `std`, `min`) per boarding/alighting passenger + `door_close_s`. In **Flexible Mode** (external JSONs missing door fields), a default `10.0s` door stop duration is applied.
* **Door Obstruction Sensor (`enable_door_sensor`):** Disabled by default for strict seeded contract runs; when enabled, models real-time door blockages (`isDoorBlocked`) that delay departure and send `ElevatorState` updates so the allocator routes new calls to unobstructed cars.

---

## 6. System Architecture (Python PC + ESP32)

The simulator is strictly decoupled from the allocation brain via a single Python `ElevatorAllocator` interface matching the class contract:

```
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
                                              | Config / Request /
                                              | ElevatorState
                                              | <--- Response
                                              v
                       +--------------------------------------+
                       |        ESP32 Microcontroller         |
                       |   [ Stateful Allocation Firmware ]   |
                       +--------------------------------------+
```

---

## 7. Standardized Contract & Data Formats

* **`config.json` (Class Contract):** Strictly validated against `elevator-contract.schema.json` (`additionalProperties: false`). Algorithm hyperparameters (`alpha`, `gamma`, `t_max`, `c_zone`) are kept in a separate optional `algo_config.json` (with built-in defaults) so any peer `config.json` runs out of the box.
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

## 8. Planned Repository Structure

```text
smart-elevator-system/
├── README.md                  # Project overview (this file)
├── docs/
│   ├── SRS.md                 # Software Requirements Specification
│   ├── SOW.md                 # Statement of Work & Milestones
│   ├── CONTRACT.md            # Shared class JSON/CSV contract
│   ├── architecture/          # HLD, LLD, and UML class diagrams
│   └── final_report.md        # Benchmark results & project conclusions
├── config/
│   ├── example.config.json    # Class-contract building configuration
│   └── algo_config.json       # Optional algorithm tuning parameters
├── data/
│   ├── input/                 # Generated requests.csv workloads
│   └── output/                # Simulator output.csv logs
├── simulator/                 # Python package: models, physics, allocators, sim & GUI
├── esp32/                     # Embedded firmware for ESP32 microcontroller
└── tests/                     # pytest unit tests, edge cases, validator & benchmarks
```

---

## 9. Project Roadmap & Progress

- [x] **M1 — Foundation, Mathematical Model & Contract Alignment:** Repository setup, optimization model, `SRS.md`, `SOW.md`, and full alignment with `CONTRACT.md`.
- [ ] **M2 — Architecture & OOD:** High-Level Design (Python + ESP32), Low-Level Design (UML class diagrams & public APIs), and detailed algorithm pseudocode.
- [ ] **M3 — Config Validator & Workload Generator:** Strict contract validator (all 8 semantic rules + JSON Schema) and seeded `requests.csv` generator.
- [ ] **M4 — Simulator, Allocators & GUI:** Kinematic physics engine, door obstruction sensor flag, `SmartAllocator` + `FCFS`/`SCAN` baselines, Python GUI, and `output.csv` exporter.
- [ ] **M5 — Testing & Benchmarking:** `pytest` suite, edge cases, invariant validator, and multi-scenario performance comparisons.
- [ ] **M6 — ESP32 Wireless Integration:** Porting the $O(M \cdot s)$ stateful engine to ESP32 and live WiFi/BLE communication with the Python simulator.
- [ ] **M7 — Final Analysis:** Latency comparison (PC vs. ESP32), performance summary, and engineering conclusions.

---

## 10. Project Documentation

* [**Software Requirements Specification (`docs/SRS.md`)**](docs/SRS.md) — Full functional & non-functional requirements, kinematics, and contract compliance.
* [**Statement of Work (`docs/SOW.md`)**](docs/SOW.md) — Scope, milestones, acceptance criteria, and risk mitigation plan.