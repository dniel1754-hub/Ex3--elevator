# Shared Class Contract (`CONTRACT.md`)

**JSON Schema:** [`docs/elevator-contract.schema.json`](elevator-contract.schema.json)

All building configurations, wireless protocol messages, and CSV datasets exchanged across the simulator, generator, Web UI, and ESP32 controller comply with the rules below.

---

## 1. General Conventions

| Item | Convention |
| :--- | :--- |
| Time | `time_s` as non-negative `float` seconds from `t = 0.0` |
| Floors | `int` (`< 0` = basement, `0` = ground) |
| Speed | `floors/s` (`> 0`) |
| Acceleration | `floors/s²` (`> 0`, symmetric deceleration magnitude) |
| Weight | `kg` (`> 0`) |
| Key naming | `snake_case` |
| Identifiers | String IDs (`"E1"`, `"R1"`) |
| Strict schema | `additionalProperties: false` everywhere in `config.json` |

> **Separation Rule:** Algorithm hyperparameters (`alpha`, `gamma_min`, `gamma_max`, `t_max_s`, `c_zone`, etc.) and request-generator settings MUST NEVER be added to `config.json`. Keep them in a separate `algo_config.json` or CLI flags.

---

## 2. `SimulationConfig` JSON Structure

```json
{
  "seed": 42,
  "building": {
    "name": "Ariel Tower",
    "address": "Optional address string",
    "floors": { "min": -2, "max": 20 },
    "metadata": {
      "building_type": "office",
      "lobby_floor": 0,
      "occupants": 1200,
      "timezone": "Asia/Jerusalem",
      "notes": "Optional notes"
    },
    "elevators": [
      {
        "id": "E1",
        "floors": { "min": -2, "max": 20 },
        "initial_floor": 0,
        "max_weight_kg": 1000.0,
        "max_persons": 13,
        "door_open_s": 2.0,
        "door_close_s": 2.0,
        "max_speed_floors_per_s": 2.0,
        "acceleration_floors_per_s2": 1.0,
        "boarding_time_s": { "mean": 1.2, "std": 0.4, "min": 0.5 }
      }
    ]
  }
}
```

### `Floors` Type (`oneOf`)
- **Contiguous range:** `{"min": int, "max": int}` (inclusive, `max >= min`).
- **Explicit floor list (e.g. express shaft):** non-empty array of unique integers, e.g. `[0, 10, 11, ..., 20]`.

### `metadata.building_type` Enum
One of `"office"`, `"residential"`, `"hotel"`, `"hospital"`, `"mixed"`.

---

## 3. Eight Non-Schema Semantic Validation Rules (`ContractValidator`)

1. **Unique Elevator IDs:** Every elevator's `id` within `building.elevators` is unique.
2. **Floor Subset:** Every elevator's `floors` is a subset of `building.floors`.
3. **Valid Initial Floor:** Every elevator's `initial_floor` belongs to its own `floors`.
4. **Valid Ranges:** For every range `Floors`, `max >= min`.
5. **Valid Boarding Times:** For every `boarding_time_s`, `min <= mean`.
6. **Legal & Reachable Requests:** For every `Request`, `src != dst` AND at least one elevator serves **both** `src` and `dst`.
7. **Valid Lobby Floor:** If `metadata.lobby_floor` is provided, it must belong to `building.floors`.
8. **Legal Responses:** For every `Response`, the assigned `elevator_id` exists in the building AND serves **both** `src` and `dst`.

---

## 4. Protocol Messages (JSON)

- **`Request`** (strictly 1 passenger per request, $p_i = 1$):
  ```json
  {"request_id": "R1", "time_s": 3.1, "src": 0, "dst": 7}
  ```
- **`Response`** (final allocation; immutable once assigned):
  ```json
  {"request_id": "R1", "elevator_id": "E2"}
  ```
- **`ElevatorState`** (`floor` is `int` — last passed floor while moving):
  ```json
  {"elevator_id": "E1", "time_s": 14.25, "floor": 4, "queue": [7, 12], "persons": 2, "load_kg": 150.0}
  ```
  *(Optional internal extension: when the door obstruction sensor is active, `door_status` ∈ `{"closed", "open", "blocked"}` may be appended).*

---

## 5. CSV Formats (UTF-8, `,` delimiter, `.` decimal)

### `requests.csv`
Exact header: `request_id,time_s,src,dst` (sorted ascending by `time_s`, tie-break by `request_id`).

### `output.csv`
Exact header: `request_id,time_s,src,dst,elevator_id,event,floor`.  
Exactly **3 rows per served request**:
- `ASSIGN`: at request `time_s`, `floor = src`.
- `PICKUP`: exact `time_s` when doors finish opening at `src`, `floor = src`.
- `DROPOFF`: exact `time_s` when doors finish opening at `dst`, `floor = dst`.

### Full-Elevator Retry Handling (Contract Sec. 9)
If an assigned car arrives physically full (`max_persons` or `max_weight_kg`) and a waiting passenger cannot board, the simulator leaves the initial `ASSIGN` recorded, pushes an immediate `ElevatorState` update, and generates a new `Request` at that exact `time_s` with a new unique ID (`<base>_retry<k>`). The retry chain terminates with exactly one `PICKUP` and one `DROPOFF`.

---

## 6. Physics & Flexible Fallback Mode

- **Contract Kinematics (`KinematicMotionModel`):** Symmetric acceleration $a$ and max speed $v$, critical distance $d_{\text{crit}} = v^2 / a$:
  - $d = 0 \Rightarrow T(0) = 0$
  - $d \ge d_{\text{crit}}$ (trapezoidal): $T(d) = \frac{d}{v} + \frac{v}{a}$
  - $d < d_{\text{crit}}$ (triangular): $T(d) = 2\sqrt{\frac{d}{a}}$
- **Flexible / Fallback Mode (`strict=False` / `--flexible`):**
  - Accepts alternative external JSON schemas (e.g. legacy Ariel `_minFloor`, `_elevators`, `_speed`, `_startTime`, `_stopTime`).
  - Missing door & boarding times default to a **10.0 s door stop cycle** (`door_open_s=2.0`, `door_close_s=2.0`, `fixed_dwell_s=6.0`).
  - Missing acceleration selects `SimpleLinearMotionModel`.
