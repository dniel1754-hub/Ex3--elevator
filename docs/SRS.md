# Software Requirements Specification (SRS)
## End-to-End Smart Elevator Allocation System

| Document Metadata | Details |
| :--- | :--- |
| **Version** | 2.0 (Aligned with Shared Class Contract) |
| **Status** | Baseline Approved |
| **Tech Stack** | Python 3.10+ (Simulator, Generator, GUI, Tests) + ESP32 (Wireless HIL Controller) |
| **Context** | Introduction to Software Engineering (OOP/OOD) — End-to-End System Project |

---

## 1. Introduction

### 1.1 Purpose
This Software Requirements Specification (SRS) defines the functional and non-functional requirements for an end-to-end **Smart Elevator Allocation System** built in **Python** and integrated with an **ESP32** microcontroller. It aligns fully with the shared class JSON/CSV contract (`CONTRACT.md`) and serves as the blueprint for HLD, LLD, implementation, and verification.

### 1.2 Project Background & Scope
The system implements a real-time (**Strict Online**) **Destination Dispatch** elevator controller for multi-story buildings with any arbitrary fleet size ($M \ge 1$). Passengers submit their destination floor prior to boarding, and the system immediately assigns an eligible elevator car to minimize total trip time (`DROPOFF - ASSIGN`) while balancing group efficiency with individual fairness.

The project delivers four integrated subsystems:
1. **Contract Validator & Workload Generator (Python):** Validates `SimulationConfig` JSON files and generates reproducible, seeded `requests.csv` workloads.
2. **Building Simulator & GUI (Python):** Models exact elevator kinematics, per-passenger boarding times, optional door obstruction sensors, and live visual playback, exporting `output.csv`.
3. **Stateful Adaptive Allocation Engine:** A lightweight $O(M \cdot s)$ real-time optimization engine running identically in Python and on ESP32.
4. **Hardware-in-the-Loop (ESP32) Bridge:** Wireless communication (WiFi or BLE) exchanging contract JSON messages between the Python simulator and the ESP32.

### 1.3 Definitions, Acronyms, and Abbreviations
* **Destination Dispatch (DD):** Hallway destination entry with immediate, immutable elevator car assignment (`Request` $\rightarrow$ `Response`).
* **Strict Online:** Immediate synchronous response to every incoming `Request` without blocking for future arrivals.
* **SCAN / LOOK Discipline:** Monotonic internal elevator routing per sweep direction, yielding predictable travel and $O(s)$ route evaluation.
* **Excess Delay ($D_i$):** Non-essential time beyond a direct non-stop ride ($D_i = W_i - T_{direct, i}$), ensuring floor-distance fairness.
* **FloorSet (Single Offset Array):** A compact boolean array indexed by `floor - min_floor` supporting negative basement floors and non-contiguous express elevator stops in $O(1)$ time.
* **Soft Dedication:** Hotspot-based elevator assignment using a soft penalty $C_{zone} < M_{SLA}$ rather than a rigid lock.

---

## 2. Overall Description

### 2.1 Operating Modes
The simulator interacts with the allocation brain strictly through a unified `ElevatorAllocator` interface (`init`, `on_elevator_state_update`, `allocate`), supporting two interchangeable modes:
* **Local Mode (Python):** Runs `SmartAllocator`, `FCFSAllocator`, or `SCANAllocator` locally for rapid testing and benchmarking.
* **Hardware-in-the-Loop Mode (ESP32):** Runs `ESP32RemoteAllocator`, which forwards `SimulationConfig`, `Request`, and `ElevatorState` messages wirelessly (WiFi or BLE) to the ESP32 and returns the hardware's `Response`.

### 2.2 Constraints and Assumptions
* **Strict Contract Compliance:** `config.json` adheres strictly to `elevator-contract.schema.json` (`additionalProperties: false`). Algorithm hyperparameters and generator settings are stored separately (e.g., `algo_config.json` / CLI flags) so any peer `config.json` executes without modification.
* **String Identifiers:** All elevator IDs (`"E1"`) and request IDs (`"R1"`) are strings.
* **Single-Passenger Requests:** Each `Request` represents one passenger ($p_i = 1$).
* **Stateful Synchronization:** The allocator maintains an internal model of elevator queues and states, corrected dynamically whenever `ElevatorState` updates arrive from the simulator/hardware.
* **Embedded Constraints:** Core allocation must run in $O(M \cdot s)$ time with minimal RAM footprint on the ESP32.

---

## 3. Functional Requirements

### 3.1 Configuration, Validation & Request Generation
* **FR-01 (Strict & Flexible JSON Loading):**
  * *Strict Contract Mode (Default):* Validates `SimulationConfig` against the JSON Schema and all 8 semantic contract rules (unique elevator IDs, elevator floors $\subseteq$ building floors, valid `initial_floor`, `max >= min`, `min <= mean`, valid `lobby_floor`, legal `src/dst` reachability).
  * *Flexible Fallback Mode:* Supports external/non-contract JSON files by applying sensible defaults (including a default `10.0s` door stop duration and linear motion fallback when acceleration or boarding specs are omitted).
* **FR-02 (Floor Representation):** Building and elevator floors (whether range `{"min", "max"}` or array `[0, 10, ...]`) shall be represented internally via a `FloorSet` backed by a **Single Offset Array** (`idx = floor - min_floor`).
* **FR-03 (Seeded Request Generator):** Reads `SimulationConfig` (using `seed` and optional `building.metadata` hints such as `building_type`, `lobby_floor`, `occupants`) and generates a chronologically sorted `requests.csv` (`request_id,time_s,src,dst`), guaranteeing $src \neq dst$ and at least one elevator serving both `src` and `dst`.

### 3.2 Real-Time Allocation Engine
* **FR-04 (Strict Online & Fleet Agnostic):** Responds immediately to every `Request` with a valid `Response` for any fleet size $M \ge 1$. Only elevators serving both `src` and `dst` are eligible.
* **FR-05 (Global Cost Minimization & Fairness):** Selects the eligible elevator $e_j$ minimizing:

  $$\text{Score}(e_j, r) = \Delta J_{passengers}(e_j, r) + \gamma\bigl(\rho(t)\bigr) \cdot \Delta \text{BusyTime}(e_j, r) + P_{zone}(e_j, r)$$

  where:
  * **Passenger Cost:** $J_{pass}(i) = (D_i)^{\alpha} + M_{SLA} \cdot \max(0, w_{wait, i} - T_{max})$, with $D_i = W_i - T_{direct, i}$ guaranteeing equal fairness across short and long trips, $\alpha > 1$ providing smooth anti-starvation, and $M_{SLA}$ enforcing a hard waiting ceiling $T_{max}$.
  * **Load-Adaptive Resource Cost:** $\gamma(\rho(t)) = \gamma_{min} + (\gamma_{max} - \gamma_{min}) \cdot \rho(t)$, scaling grouping aggressiveness with normalized fleet utilization $\rho(t) \in [0, 1]$.
* **FR-06 (Internal Routing Discipline):** Each elevator maintains its internal stop queue under **SCAN / LOOK** discipline ($O(s)$ evaluation).
* **FR-07 (Segment Capacity & Full-Car Handling):** Checks `max_persons` (and `load_kg` vs. `max_weight_kg` when reported via `ElevatorState`) per route segment along each car's projected SCAN/LOOK path. If all cars are currently full, schedules onto the earliest future segment after disembarkation. If a car arrives physically full in simulation, the simulator generates a new `Request` with a new `request_id`.
* **FR-08 (Dynamic Hotspot Soft Dedication):** For $M \ge 2$, detects floor congestion over a sliding window and softly dedicates up to $M - 1$ cars ($P_{zone} = C_{zone} < M_{SLA}$ for external calls), only applying $P_{zone}$ if at least one other eligible elevator can serve the external request. Disabled automatically when $M = 1$.
* **FR-09 (Smart Idle Parking):** Idle cars reposition after a brief cooldown to their hotspot center or evenly distributed sub-interval midpoints across $[F_{min}, F_{max}]$, always snapping to the nearest legal floor in their `FloorSet`.

### 3.3 Physics Engine, Sensors, Simulation & GUI
* **FR-10 (Kinematics via `MotionModel` Interface):** Implements the exact contract trapezoidal/triangular motion model using `max_speed_floors_per_s` ($v$) and `acceleration_floors_per_s2` ($a$), with $d_{crit} = \frac{v^2}{a}$:

  $$T_{move}(d) = \begin{cases} \frac{d}{v} + \frac{v}{a} & d \ge d_{crit} \\ 2\sqrt{\frac{d}{a}} & d < d_{crit} \end{cases}$$

  Shared identically between simulator and allocator (including $T_{direct, i}$ calculation).
* **FR-11 (Doors, Boarding & Optional Obstruction Sensor):**
  * *Contract Default:* Stop time consists of `door_open_s` (at which `PICKUP`/`DROPOFF` timestamps are logged), seeded normal `boarding_time_s` (`max(min, N(mean, std))`) per boarding/alighting passenger, and `door_close_s`. The allocator estimates future stops using `boarding_time_s.mean`.
  * *Optional Door Obstruction Sensor (`enable_door_sensor`):* When enabled, simulates door blockages (`isDoorBlocked == true`) that hold doors open and emit `ElevatorState` updates so the allocator routes incoming calls away from delayed cars.
* **FR-12 (GUI & Standardized Output):** Provides a live Python GUI displaying floors, shafts, car positions, directions, passenger counts, waiting queues, door-sensor/hotspot status, and live metrics (`DROPOFF - ASSIGN`, `PICKUP - ASSIGN`, max wait). Exports `output.csv` with exact header `request_id,time_s,src,dst,elevator_id,event,floor` (`ASSIGN`, `PICKUP`, `DROPOFF`).

### 3.4 Embedded Hardware Integration (ESP32)
* **FR-13 (ESP32 Firmware & Wireless Protocol):** Implements the stateful $O(M \cdot s)$ allocation engine on ESP32, exchanging `SimulationConfig`, `Request`, `Response`, and `ElevatorState` JSON messages with the Python simulator over WiFi or BLE.

---

## 4. Non-Functional Requirements

* **NFR-01 (Performance):** $O(M \cdot s)$ per allocation; $< 10\text{ms}$ locally in Python and $< 100\text{ms}$ average round-trip via ESP32 wireless HIL (measured `~61.8ms` overall RTT / `~82.9ms` `/allocate` over Wi-Fi on single-core 160 MHz ESP32-C6).
* **NFR-02 (Modularity):** Pluggable `ElevatorAllocator` and `MotionModel` interfaces allow swapping algorithms, hardware bridges, or physics models with zero simulator changes.
* **NFR-03 (Correctness Invariants):** 100% of requests satisfy $t_{assign} \le t_{pickup} < t_{dropoff}$, every assigned elevator serves both `src` and `dst`, and capacity is never exceeded.
* **NFR-04 (Reproducibility):** Identical `config.json` + `seed` + `requests.csv` produces identical `output.csv` results across runs.
