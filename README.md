# Ex3--elevator
# Smart Elevator Allocation System (End-to-End)

![Status](https://img.shields.io/badge/Status-Design%20%26%20Planning-blue)
![Architecture](https://img.shields.io/badge/Architecture-PC%20Simulator%20%2B%20ESP32-brightgreen)
![Paradigm](https://img.shields.io/badge/Control-Online%20Destination%20Dispatch-orange)

An end-to-end **Smart Elevator Control System** combining real-time optimization algorithms, a physical building simulator with a live Graphical User Interface (GUI), and wireless **Hardware-in-the-Loop (ESP32)** execution.

> **New to elevator algorithms or software engineering?** This README is written from the ground up—every concept is explained in plain English before diving into the technical details.

---

## Table of Contents

1. [What Is This Project? (Plain-English Overview)](#1-what-is-this-project-plain-english-overview)
2. [Why Traditional Elevators Are Slow — And How We Fix It](#2-why-traditional-elevators-are-slow--and-how-we-fix-it)
3. [Key System Features](#3-key-system-features)
4. [How the Smart Algorithm Works (Step-by-Step)](#4-how-the-smart-algorithm-works-step-by-step)
5. [System Architecture (PC + ESP32)](#5-system-architecture-pc--esp32)
6. [Data Formats (Configuration, Input & Output)](#6-data-formats-configuration-input--output)
7. [Planned Repository Structure](#7-planned-repository-structure)
8. [Project Roadmap & Progress](#8-project-roadmap--progress)
9. [Project Documentation](#9-project-documentation)

---

## 1. What Is This Project? (Plain-English Overview)

Imagine a busy 20-story office building at 9:00 AM. Dozens of people arrive in the lobby at the same time, heading to different floors. If elevators make poor decisions—stopping on every single floor, sending empty cars to the wrong places, or leaving a single person waiting on floor 14 forever—everyone wastes time.

This project designs and builds a complete **smart brain** for a multi-elevator building from scratch:
* **It works for any building and any number of elevators ($M \ge 1$):** Whether the building has 1 elevator or 15, the system adapts automatically using a configuration file.
* **It makes decisions in real time (*Online*):** Just like in the real world, the system cannot see the future—it must assign an elevator the moment passengers make a request.
* **It runs both in software and on real hardware:** We simulate the entire building visually on a PC, and we also run the actual decision-making brain on a tiny wireless microcontroller (**ESP32**) that communicates with the PC over WiFi or Bluetooth (BLE).

---

## 2. Why Traditional Elevators Are Slow — And How We Fix It

### The Old Way: "Up / Down" Buttons
In a classic elevator, you only press "Up" or "Down" in the hallway. The elevator has **no idea** where you want to go until you step inside and press a floor number. As a result, 6 people going to 6 completely different floors all crowd into the same car, forcing it to make 6 separate stops.

### Our Way: Destination Dispatch (DD)
In a modern **Destination Dispatch** system, passengers type their **target floor** on a hallway keypad *before* getting in. Because the system knows everyone's destination ahead of time, it immediately replies: *"Please take Elevator 2."*

This allows the system to **group passengers heading to the same or nearby floors** into the same elevator—dramatically cutting down unnecessary stops and total waiting time.

---

## 3. Key System Features

* **Fleet-Size Agnostic ($M \ge 1$):** Zero hard-coded elevator counts or floor numbers. Supports both identical and mixed elevator fleets (different speeds or capacities).
* **Group Efficiency + Individual Fairness:** Prioritizes emerging groups of passengers to maximize building throughput, while mathematically guaranteeing that a lone passenger on a quiet floor will never wait forever (*anti-starvation*).
* **Floor-Distance Equality:** Treats a passenger traveling 2 floors and a passenger traveling 40 floors with equal fairness by measuring *excess delay* rather than raw travel time.
* **Dynamic Traffic & Hotspot Adaptation:** Automatically detects localized congestion (e.g., a conference letting out on floor 12) and temporarily dedicates elevator(s) to that zone while keeping at least one car free for the rest of the building.
* **Smart Idle Parking:** When elevators finish their trips, they don't sit randomly where they last stopped—they reposition to cover the building evenly (or wait directly at an active hotspot).
* **Real-Time Door Obstruction Sensor:** Models a realistic safety sensor (`isDoorBlocked`). If someone holds the door open, the elevator stays put and the system immediately recalculates arrival times so new passengers are routed to faster, unobstructed cars.
* **Hardware-in-the-Loop (ESP32):** Designed with ultra-fast linear complexity ($O(M \cdot s)$) so the exact same allocation brain runs smoothly on a resource-constrained ESP32 microcontroller.

---

## 4. How the Smart Algorithm Works (Step-by-Step)

Think of the allocation engine as an **intelligent dispatcher** running a 7-step loop every time requests arrive.

### Step 1: Short Collection Window & Clustering (*Micro-Batching*)
If the system reacts blindly to every single button press in isolation, it can make short-sighted choices (like sending 4 separate empty elevators for 4 people arriving 0.5 seconds apart).
* Instead, the system collects single-passenger requests (`time, src, target`, where each request represents $p_i = 1$ person) over a brief configurable window $\Delta t_{batch}$ (e.g., $1.0$ second).
* Requests sharing the same origin floor, direction, and identical or adjacent target floors are grouped into **clusters** (emerging passenger groups).

### Step 2: Deciding Who Gets Assigned First (Layer B — Group Priority + Aging)
Before picking elevators, the dispatcher sorts the clusters in the current window from highest to lowest priority:

$$\text{Priority}(c) = \sum_{i \in c} \Bigl(1 + \beta \cdot (t_{now} - t_i)\Bigr), \quad \text{with } \beta = 0.1$$

* **What this means in plain English:**
  * Every person in a cluster starts with a base score of **$1$** (so a group of 4 people starts with a score of $4$, beating a single person with a score of $1$).
  * $(t_{now} - t_i)$ is how many seconds person $i$ has already waited.
  * With $\beta = 0.1$, **every 10 seconds of waiting adds $+1$ point** (equivalent to one extra person). If a lone passenger waits 35 seconds, their score becomes $1 + 0.1 \times 35 = 4.5$, automatically jumping ahead of a brand-new group of 4 people!

### Step 3: Detecting Traffic Hotspots (*Soft Dedication*)
The system tracks recent requests over a sliding time window to spot sudden crowds (such as morning lobby rush or a conference starting/ending on a specific floor).
* If $M = 1$ (single-elevator building), this feature turns off automatically.
* If $M \ge 2$ and a hotspot is detected, up to $M - 1$ elevators are assigned to serve that hotspot—**always reserving at least one general-purpose elevator** for the rest of the building.
* **Why "Soft" Dedication?** Dedicated cars are not rigidly locked. Taking an outside request simply adds a zone penalty $P_{zone} = C_{zone}$ (while hotspot requests have $P_{zone} = 0$). Under normal conditions the car stays focused on the hotspot, but during a starvation emergency elsewhere in the building, it can flex to help.

### Step 4: Scoring Every Elevator Globally (Layer A — Cost Minimization)
For each cluster $c$, the dispatcher evaluates **every elevator** $e_j \in \{1, \dots, M\}$ and picks the one with the lowest added cost ($\arg\min$):

$$\text{Score}(e_j, c) = \underbrace{\Delta J_{passengers}(e_j, c)}_{\text{Added passenger delay \& fairness}} + \underbrace{\gamma\bigl(\rho(t)\bigr) \cdot \Delta \text{BusyTime}(e_j, c)}_{\text{Load-adaptive elevator resource cost}} + \underbrace{P_{zone}(e_j, c)}_{\text{Hotspot zone penalty}}$$

Here is what each piece does:

1. **Passenger Delay & Fairness ($\Delta J_{passengers}$):**
   We measure the *change* ($\Delta$) in total passenger "pain" for both the new passenger(s) and everyone already assigned to elevator $e_j$. For each passenger $i$:
   $$J_{pass}(i) = (D_i)^{\alpha} + M_{SLA} \cdot \max\bigl(0,\; w_{wait, i} - T_{max}\bigr)$$
   * **Excess Delay ($D_i = W_i - T_{direct, i}$):** We subtract the unavoidable non-stop ride time ($T_{direct, i}$) from the passenger's total time ($W_i$). This measures *only* wasted time (hallway wait + intermediate stops), ensuring a 2-floor trip and a 40-floor trip get equal treatment.
   * **Convex Penalty ($\alpha > 1$, e.g., $1.5$ or $2.0$):** Raising delay to a power makes every extra second of waiting hurt progressively more, naturally preventing anyone from being pushed back endlessly.
   * **Emergency Red Line ($T_{max}$ & $M_{SLA}$):** If a passenger's hallway waiting time $w_{wait, i}$ crosses the maximum ceiling $T_{max}$ (e.g., 60 seconds), a massive emergency penalty $M_{SLA} > C_{zone}$ kicks in—immediately prioritizing them and even overriding Soft Dedication if needed.

2. **Load-Adaptive Elevator Resource Cost ($\gamma(\rho(t)) \cdot \Delta \text{BusyTime}$):**
   $\Delta \text{BusyTime}$ measures how many extra seconds of work elevator $e_j$ must perform to serve cluster $c$ (0 extra seconds if it is already stopping at those exact floors; large cost if waking up an idle car). Its weight adapts to current building load $\rho(t) \in [0, 1]$:
   $$\gamma\bigl(\rho(t)\bigr) = \gamma_{min} + (\gamma_{max} - \gamma_{min}) \cdot \rho(t)$$
   * **Quiet building ($\rho \approx 0$):** $\gamma$ is tiny $\rightarrow$ idle cars launch immediately for fast, direct VIP service.
   * **Rush hour ($\rho \to 1$):** $\gamma$ rises $\rightarrow$ the system aggressively groups passengers with identical or nearby stops and protects idle cars.

### Step 5: Internal Routing (*SCAN / LOOK Discipline*)
Inside each elevator, stops are strictly ordered using the industry-standard **SCAN / LOOK** rule: the elevator keeps moving in its current direction until its farthest stop in that direction, then reverses.
* **No "yo-yo" rides:** Passengers experience smooth, predictable travel.
* **Blazing fast for ESP32:** Evaluating a route takes linear $O(s)$ time (where $s$ is the active stop count), making total allocation complexity $O(M \cdot s)$—executing in microseconds on embedded hardware instead of freezing on exponential permutations.

### Step 6: Capacity Enforcement & Cluster Splitting
* If the winning elevator has enough passenger/weight capacity along the required trip segment, the whole cluster boards together.
* If the cluster exceeds the car's remaining capacity, it is **automatically split**: as many passengers as fit take the optimal car, and the rest are immediately assigned to the next closest available elevator(s).
* If *all* elevators are full right now, capacity is evaluated **per future route segment** along each car's SCAN/LOOK trajectory, booking the passenger onto the earliest round-trip segment after the car empties. A valid elevator ID is always returned.

### Step 7: Real-Time Door Sensors & Smart Idle Parking
* **Door Obstruction Sensor:** Each stop uses a fixed base door duration (e.g., $10\text{s}$ from JSON). If `isDoorBlocked == true`, the doors stay open and the simulator updates that elevator's projected arrival times in real time so new calls automatically avoid the delayed car.
* **Smart Idle Parking:** After a brief cooldown with no remaining stops:
  * **Hotspot cars** park at the center of their assigned zone (or directly at a single congested origin floor).
  * **General-purpose cars ($M_{gen}$)** spread evenly across the building's floor range $[F_{min}, F_{max}]$ at sub-interval midpoints:
    $$F_{park}(k) = \text{round}\!\left(F_{min} + \frac{2k - 1}{2 M_{gen}} \cdot (F_{max} - F_{min})\right), \quad k = 1, \dots, M_{gen}$$

---

## 5. System Architecture (PC + ESP32)

The core engineering principle of this system is **Decoupling**: the building simulator does not care *where* the allocation decision comes from. It talks to a single `ElevatorAllocator` interface, making it effortless to switch between local algorithms (for benchmarking) and the wireless ESP32 microcontroller.

```text
+-------------------------------------------------------------------+
|                        PC SIMULATION SUITE                        |
|                                                                   |
|  [ JSON Config ] ---> [ Request Generator ]                       |
|         |                       |                                 |
|         v                       v                                 |
|  +-------------------------------------------+     +-----------+  |
|  |         Physical Building Simulator       | --> |  Live GUI |  |
|  |  (Kinematics, Capacity, Door Sensors)     |     +-----------+  |
|  +-------------------------------------------+                    |
|                |                      |                           |
|                | calls allocate()     v                           |
|                |             [ Output Log Exporter ]              |
|                v                                                  |
|  +-------------------------------------------+                    |
|  |        ElevatorAllocator Interface        |                    |
|  +-------------------------------------------+                    |
|         |                             |                           |
|         v (Local Mode)                v (Hardware-in-the-Loop)    |
|  +-----------------------+     +------------------------+         |
|  | Local Allocators      |     | ESP32 Wireless Bridge  |         |
|  | - Adaptive Smart Algo |     | (WiFi or BLE Client)   |         |
|  | - Classic SCAN        |     +------------------------+         |
|  | - Baseline FCFS       |                  |                     |
|  +-----------------------+                  | Wireless (WiFi/BLE) |
+---------------------------------------------|---------------------+
                                              | (time, src, target)
                                              | <--- elevator_id
                                              v
                       +--------------------------------------+
                       |        ESP32 Microcontroller         |
                       |   [ Adaptive Allocation Firmware ]   |
                       +--------------------------------------+
```

---

## 6. Data Formats (Configuration, Input & Output)

### Simulation Configuration (`config.json` — Planned Schema)
All building dimensions, elevator physics, traffic profiles, and algorithm hyperparameters are centralized in JSON for reproducibility and class-wide compatibility:

```json
{
  "building": {
    "min_floor": 0,
    "max_floor": 20,
    "num_elevators": 4
  },
  "elevator_defaults": {
    "speed_floors_per_sec": 1.0,
    "start_time_sec": 1.5,
    "stop_time_sec": 1.5,
    "door_time_sec": 10.0,
    "capacity_passengers": 8
  },
  "simulation": {
    "duration_sec": 3600,
    "traffic_pattern": "morning_rush",
    "seed": 42
  },
  "algorithm": {
    "batch_window_sec": 1.0,
    "alpha": 1.5,
    "beta": 0.1,
    "t_max_sec": 60.0,
    "m_sla": 1000.0,
    "c_zone": 250.0
  }
}
```

### Input Request List (`requests.csv`)
Each row represents one passenger request ($p_i = 1$) sorted chronologically:

```csv
time,src,target
1.2,0,12
1.5,0,13
2.0,5,0
```

### Simulator Output Log (`output.csv`)
Matches the input request format, augmented with the assigned `elevator_id` and explicit entries for every physical elevator stop:

```csv
event_type,time,src,target,elevator_id
CALL,1.2,0,12,0
CALL,1.5,0,13,0
CALL,2.0,5,0,1
STOP,1.2,0,0,0
STOP,16.2,12,12,0
STOP,28.7,13,13,0
```

*(Note: Exact column names and JSON keys will be finalized during class-wide schema alignment in Milestone M3.)*

---

## 7. Planned Repository Structure

```text
smart-elevator-system/
├── README.md                  # Project overview (this file)
├── docs/
│   ├── SRS.md                 # Software Requirements Specification
│   ├── SOW.md                 # Statement of Work & Milestones
│   ├── architecture/          # HLD, LLD, and UML class diagrams
│   └── final_report.md        # Benchmark results & project conclusions
├── config/
│   └── config.json            # Standardized simulation & algorithm parameters
├── data/
│   ├── input/                 # Generated time-based passenger request lists
│   └── output/                # Simulator output logs (allocations + stops)
├── simulator/                 # PC simulator, allocators (Adaptive/SCAN/FCFS) & GUI
├── esp32/                     # Embedded C/C++ firmware for ESP32 microcontroller
└── tests/                     # Unit tests, edge cases, invariant validator & benchmarks
```

---

## 8. Project Roadmap & Progress

- [x] **M1 — Foundation & Mathematical Model:** Repository setup, formal optimization problem definition, `SRS.md`, and `SOW.md`.
- [ ] **M2 — Architecture & OOD:** High-Level Design (PC + ESP32), Low-Level Design (UML class diagrams & public APIs), and detailed algorithm pseudocode.
- [ ] **M3 — Config & Workload Generator:** Class-aligned JSON configuration and seeded time-based request generator.
- [ ] **M4 — Simulator, Allocators & GUI:** Physics engine with door obstruction sensor, adaptive algorithm + FCFS/SCAN baselines, GUI, and output logger.
- [ ] **M5 — Testing & Benchmarking:** Unit tests, extreme edge cases, automated invariant validator, and multi-scenario performance comparisons.
- [ ] **M6 — ESP32 Wireless Integration:** Porting the $O(M \cdot s)$ allocation engine to ESP32 and live WiFi/BLE communication with the simulator.
- [ ] **M7 — Final Analysis:** Latency comparison (PC vs. ESP32), performance summary, and engineering conclusions.

---

## 9. Project Documentation

For complete technical specifications, requirements, and project management details, see:
* **[Software Requirements Specification (`docs/SRS.md`)](docs/SRS.md)** — Full functional & non-functional requirements and mathematical definitions.
* **[Statement of Work (`docs/SOW.md`)](docs/SOW.md)** — Scope, milestones, acceptance criteria, and risk mitigation plan.
