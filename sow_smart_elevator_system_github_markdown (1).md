# Statement of Work (SOW)
## End-to-End Smart Elevator Allocation System

| Document Metadata | Details |
| :--- | :--- |
| **Version** | 2.0 (Aligned with Shared Class Contract) |
| **Tech Stack** | Python (Simulator, Generator, GUI, `pytest`) + ESP32 (WiFi/BLE) |
| **Date** | December 2026 |

---

## 1. Executive Summary & Project Objectives

This Statement of Work (SOW) defines the deliverables, engineering milestones, acceptance criteria, and risk mitigation plan for designing and implementing an **End-to-End Smart Elevator Allocation System**.

The project delivers a contract-compliant **Python** simulation suite and a wireless **ESP32** hardware controller implementing a **Strict Online Destination Dispatch** algorithm. The system minimizes total passenger time (`DROPOFF - ASSIGN`) across any building topology ($M \ge 1$, basement floors, express elevators, heterogeneous fleets) while balancing group throughput, floor-distance fairness ($D_i$), anti-starvation ($T_{max}$), and real-time sensor synchronization (`ElevatorState`).

---

## 2. Scope of Work

### 2.1 In-Scope Deliverables
* **Source Control & Documentation:** Structured GitHub repository with `README.md`, `docs/SRS.md`, `docs/SOW.md`, `docs/CONTRACT.md`, HLD/LLD diagrams, and final report.
* **Contract Compliance & Validation:** JSON Schema + 8-rule semantic validator (`ContractValidator`), `FloorSet` (Single Offset Array), and a Flexible Fallback loader for external JSONs.
* **Physics & Workload Generator (Python):** Exact trapezoidal/triangular `MotionModel`, seeded normal `boarding_time_s` engine, and `requests.csv` generator leveraging `building.metadata`.
* **Simulator, Allocators & GUI (Python):** Full building simulator with optional `enable_door_sensor` flag, `SmartAllocator` + `FCFS`/`SCAN` baselines, live GUI, and `output.csv` exporter (`ASSIGN`/`PICKUP`/`DROPOFF`).
* **Verification & Benchmarking (`pytest`):** Unit tests, edge-case tests (express cars, negative floors, full cars, $M=1$), automated output invariant validator, and benchmark comparisons.
* **ESP32 Wireless Integration:** Stateful $O(M \cdot s)$ allocation firmware on ESP32 communicating with the Python simulator over WiFi or BLE.
* **Final Summary Report:** Comparative benchmark analysis (algorithms and PC vs. ESP32 latency) and engineering conclusions.

### 2.2 Out-of-Scope
* Mechanical construction of physical elevator shafts, motors, or physical optical door sensors.
* External consumer mobile apps or physical RFID/keycard hardware.
* Production-grade network security (TLS/enterprise authentication) on the local WiFi/BLE link.

---

## 3. Work Breakdown Structure (WBS) & Milestones

| Milestone | Phase Name | Key Engineering Activities | Primary Deliverables |
| :--- | :--- | :--- | :--- |
| **M1** | **Foundation, Math Model & Contract Alignment** | Initialize Git repo; finalize optimization model; align all physics, doors, and data structures with `CONTRACT.md`; author `SRS.md`, `SOW.md`, and `README.md`. | GitHub Repo, `README.md`, `docs/SRS.md`, `docs/SOW.md` |
| **M2** | **Architecture & OOD (HLD / LLD)** | Design Python + ESP32 HLD (including WiFi/BLE protocol choice) and LLD (UML class diagrams, `ElevatorAllocator`, `MotionModel`, `FloorSet`). | HLD & LLD docs, UML diagrams, pseudocode |
| **M3** | **Validator, Physics & Workload Generator** | Implement `ContractValidator`, `FloorSet`, `KinematicMotionModel`, and seeded `requests.csv` generator; verify on `example.config.json`. | Python model/physics/generator modules + sample `requests.csv` |
| **M4** | **Simulator, Allocators & GUI** | Build physical simulator, door obstruction sensor flag, `SmartAllocator` + `FCFS`/`SCAN` baselines, Python GUI, and `output.csv` exporter. | Working Python simulator, GUI, and `output.csv` logs |
| **M5** | **Testing & Benchmarking** | Implement `pytest` unit/edge-case tests, automated `output.csv` invariant validator, and multi-scenario benchmarks. | `/tests` suite, validator tool, benchmark charts |
| **M6** | **ESP32 Firmware & Wireless Integration** | Port stateful $O(M \cdot s)$ allocator to ESP32; implement WiFi/BLE bridge (`ESP32RemoteAllocator`); verify live HIL simulation. | `/esp32` firmware, protocol spec, live HIL demo |
| **M7** | **Final Analysis & Delivery** | Analyze algorithm gains and PC vs. ESP32 latency; finalize `docs/final_report.md` and release tag. | Final report, clean tagged GitHub release |

---

## 4. Acceptance Criteria

1. **Contract Compliance:** Passes JSON Schema validation and all 8 semantic contract rules; generates valid `requests.csv` and `output.csv` (`ASSIGN`, `PICKUP`, `DROPOFF`).
2. **Zero Invariant Violations:** 100% of `pytest` and output validator checks pass—no dropped requests, no illegal floor assignments, and no capacity breaches.
3. **Topology Independence:** Executes without code changes on `example.config.json` and diverse topologies ($M=1$, $M=4$, negative floors, express elevators, heterogeneous speeds).
4. **Demonstrated Optimization Gain:** `SmartAllocator` measurably outperforms `FCFS` (and improves upon classic `SCAN`) in average and worst-case `DROPOFF - ASSIGN` time under peak and hotspot workloads.
5. **Verified HIL Operation:** Python simulator exchanges live contract JSON messages with the ESP32 over WiFi/BLE and drives the GUI from hardware allocations.

---

## 5. Risk Management & Mitigation Plan

| Risk | Potential Impact | Mitigation Strategy |
| :--- | :--- | :--- |
| **External/Non-Contract JSON Inputs** | Parser crashes on missing optional fields | Separate `Strict Contract Mode` (default) from `Flexible Fallback Mode` (10s door default, linear motion fallback). |
| **ESP32 RAM / Compute Limits** | Slow responses or firmware crashes | Enforce $O(M \cdot s)$ SCAN/LOOK routing and compact `FloorSet` Offset Arrays; keep payloads minimal. |
| **PC–ESP32 State Drift** | Suboptimal hardware decisions | Test wireless transport first with a dummy allocator; synchronize real-time delays via contract `ElevatorState` updates. |
| **Express Car Starvation Under Hotspots** | Floors served by only one car get ignored | Apply Soft Dedication penalty $C_{zone}$ only when another eligible car serves the request, and enforce $M_{SLA} > C_{zone}$. |
| **Suboptimal Hyperparameters ($\alpha, \gamma, C_{zone}$)** | Over-grouping in light traffic or poor rush-hour throughput | Keep parameters in `algo_config.json` and run fast headless Python parameter sweeps before finalizing defaults. |