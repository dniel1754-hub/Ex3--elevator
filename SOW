# Statement of Work (SOW)
## End-to-End Smart Elevator Allocation System

| Document Metadata | Details |
| :--- | :--- |
| **Version** | 2.0 (Aligned with Shared Class Contract & Python Stack) |
| **Project Type** | Full-Stack Software Engineering & Embedded IoT Capstone Assignment |
| **Target Platform** | Python 3.10+ Desktop Simulator & GUI (PC) + ESP32 Controller (WiFi/BLE) |
| **Date** | December 2026 |

---

## 1. Executive Summary & Project Objectives

This Statement of Work (SOW) defines the deliverables, engineering phases, acceptance criteria, and risk mitigation plan for designing and implementing an **End-to-End Smart Elevator Allocation System**.

The project delivers a **Strict-Online Destination Dispatch** system in **Python** that minimizes total passenger trip time (`DROPOFF - ASSIGN`) across any arbitrary building topology ($M \ge 1$ elevators, negative basement floors, express shafts, and heterogeneous kinematics). The solution balances group efficiency with individual fairness, complies 100% with the shared class JSON/CSV contract (`CONTRACT.md`), visualizes operations in a live GUI, and proves embedded feasibility by running the live stateful allocation logic on an **ESP32 microcontroller** connected wirelessly to the PC simulator.

---

## 2. Scope of Work

### 2.1 In-Scope Deliverables
* **Source Control & Documentation:** A structured GitHub repository containing Python source code, ESP32 firmware, architectural diagrams, test suites, `SRS.md`, `SOW.md`, and final performance analysis.
* **Mathematical Formulation:** Formal definition of the online optimization model featuring Excess Delay ($D_i$) fairness, SLA anti-starvation capping ($T_{max}$), load-adaptive resource costing ($\Delta\text{BusyTime}$), SCAN/LOOK routing, dynamic hotspot Soft Dedication, and Smart Idle Parking.
* **System Architecture (HLD & LLD):** High-level component architecture covering both Python PC and ESP32 execution paths, plus detailed object-oriented Low-Level Design (UML class diagrams, `ElevatorAllocator` and `MotionModel` interfaces, `FloorSet` offset array).
* **Contract Validator & Traffic Generator:** Full validation against `elevator-contract.schema.json` + all 8 semantic rules, plus a seeded `requests.csv` generator leveraging `building.metadata`.
* **Full Python Simulator, GUI & Output Logger:** Complete kinematic elevator simulator (trapezoidal/triangular motion, seeded per-passenger boarding, optional door obstruction sensor flag), live Python GUI, baseline algorithms (`FCFS` / `SCAN`), and exact `output.csv` export (`ASSIGN`, `PICKUP`, `DROPOFF`).
* **Verification & Benchmarking Suite:** Automated `pytest` unit tests, edge-case tests, an output correctness validator, and multi-scenario quantitative benchmarks.
* **ESP32 Wireless Integration:** Embedded implementation of the $O(M \cdot s)$ stateful allocation engine on an ESP32 exchanging contract JSON messages with the Python simulator over WiFi or BLE.
* **Final Summary Report:** Concise engineering report documenting benchmark results, PC vs. ESP32 latency comparisons, and key lessons learned.

### 2.2 Out-of-Scope
* Physical mechanical construction of scale elevator shafts, motors, pulleys, or physical optical sensors.
* External consumer-facing mobile applications or physical RFID/keycard hardware terminals.
* Production-grade network security (TLS certificate management, enterprise authentication) on the local WiFi/BLE channel.

---

## 3. Work Breakdown Structure (WBS) & Milestones

| Milestone | Phase Name | Key Engineering Activities | Primary Deliverables |
| :--- | :--- | :--- | :--- |
| **M1** | **Foundation, Math & Contract Alignment** | Initialize Git repository; formalize optimization objective and fairness mechanics; align 100% with `CONTRACT.md`; author `README.md`, `SRS.md`, and `SOW.md`. | GitHub Repo, `README.md`, `docs/SRS.md`, `docs/SOW.md` |
| **M2** | **Architecture & Object-Oriented Design** | Design HLD (Python Simulator + ESP32 bridge) and LLD (UML class diagrams, `ElevatorAllocator`, `MotionModel`, `FloorSet`); write allocation pseudocode. | HLD & LLD documentation, UML diagrams, algorithm pseudocode |
| **M3** | **Config Validator & Workload Generator** | Implement strict JSON Schema + semantic validator (and flexible fallback mode); build seeded `requests.csv` generator supporting multiple traffic profiles. | Validator module, request generator, sample `requests.csv` workloads |
| **M4** | **Python Simulator, Allocators & GUI** | Build kinematic simulator and optional door-obstruction sensor; implement `SmartAllocator` + `FCFS`/`SCAN` baselines; develop Python GUI and `output.csv` exporter. | Working Python simulator, GUI, allocators, validated `output.csv` logs |
| **M5** | **Testing & Performance Benchmarking** | Execute `pytest` suite: unit tests, edge cases ($M=1$, express shafts, full capacity), invariant validator, and multi-scenario benchmarks. | `/tests` suite, output validator tool, benchmark comparison charts |
| **M6** | **ESP32 Firmware & Wireless Integration** | Port the $O(M \cdot s)$ stateful allocation engine to ESP32; implement WiFi/BLE JSON protocol (`SimulationConfig`, `Request`, `Response`, `ElevatorState`). | `/esp32` firmware, wireless bridge, live HIL demonstration |
| **M7** | **Final Analysis & Delivery** | Compile benchmark insights, PC vs. ESP32 latency measurements, and engineering conclusions; finalize repository release. | Final summary report, clean tagged release in GitHub |

---

## 4. Acceptance Criteria

The project shall be considered complete when all of the following criteria are verified:
1. **Zero Invariant Violations:** 100% of `pytest` unit tests, edge-case tests, and output validator checks pass—every request satisfies $t_{assign} \le t_{pickup} < t_{dropoff}$, every assigned car serves both `src` and `dst`, and capacity is never exceeded.
2. **Full Contract Compatibility:** The simulator runs without modification on `example.config.json` and any valid peer `config.json` (including $M=1$, $M=3$, $M=8$, negative floors, and express elevators).
3. **Demonstrated Optimization Gain:** `SmartAllocator` achieves a measurable reduction in average and worst-case `DROPOFF - ASSIGN` trip times compared to `FCFS` under peak and hotspot scenarios.
4. **Output Specification Compliance:** Generated `output.csv` strictly matches the contract header and 3-event-per-request structure.
5. **Verified Hardware-in-the-Loop Operation:** The Python simulator transmits live requests to the ESP32 via WiFi or BLE, receives valid `Response` assignments, and renders the simulation in the GUI.

---

## 5. Risk Management & Mitigation Plan

| Risk | Potential Impact | Mitigation Strategy |
| :--- | :--- | :--- |
| **Strict Schema Rejection (`additionalProperties: false`)** | Crashes when loading algorithm hyperparameters | Keep `config.json` strictly contract-compliant; store algorithm tuning in a separate optional `algo_config.json` with built-in defaults. |
| **ESP32 Memory or Compute Bottlenecks** | Firmware crashes or high latency | Enforce linear $O(M \cdot s)$ SCAN/LOOK routing and compact `FloorSet` offset arrays with minimal RAM overhead. |
| **PC–ESP32 State Desynchronization** | Suboptimal allocations from hardware | Validate transport first with a dummy allocator, and synchronize actual delays/loads via `ElevatorState` messages. |
| **Express Shaft Starvation Under Hotspot Dedication** | Floors served by a single car left unattended | Apply soft penalty $P_{zone}$ only when at least one other eligible elevator serves the external request, with $M_{SLA} > C_{zone}$. |
| **Unpredictable Door Obstruction Delays** | Cascading ETA inaccuracies | Dynamically recalculate ETAs and emit `ElevatorState` whenever `isDoorBlocked` extends a stop. |
