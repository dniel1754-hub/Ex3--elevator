"""ESP32 MicroPython boot configuration & shared command dispatcher.

Deploy this ``esp32/`` folder together with ``shared/`` to the ESP32 flash root.
Only ONE wireless stack runs per boot (``MODE = "WIFI"`` or ``MODE = "BLE"``)
to conserve ESP32 heap RAM (~520 KB SRAM total).
"""

try:
    import gc
except ImportError:
    gc = None

from shared.allocator import AlgoParams, SmartElevatorAllocator
from shared.models import ElevatorState, Request, SimulationConfig

# Boot-time transport selector: "WIFI" or "BLE" (never both at once).
MODE = "WIFI"

# ---- WiFi settings ----
WIFI_SSID = "YOUR_WIFI_SSID"
WIFI_PASSWORD = "YOUR_WIFI_PASSWORD"
WIFI_CONNECT_TIMEOUT_S = 15
WIFI_AP_FALLBACK = True
WIFI_AP_SSID = "SmartElevator-ESP32"
WIFI_AP_PASSWORD = "elevator123"
HTTP_HOST = "0.0.0.0"
HTTP_PORT = 8080

# ---- BLE GATT settings (Nordic UART Service UUIDs) ----
BLE_DEVICE_NAME = "SmartElevatorESP32"
BLE_SERVICE_UUID = "6E400001-B5A3-F393-E0A9-E50E24DCCA9E"
BLE_RX_CHAR_UUID = "6E400002-B5A3-F393-E0A9-E50E24DCCA9E"  # PC -> ESP32 (write)
BLE_TX_CHAR_UUID = "6E400003-B5A3-F393-E0A9-E50E24DCCA9E"  # ESP32 -> PC (notify)
BLE_CHUNK_SIZE = 180
BLE_RX_BUF_BYTES = 512
BLE_ADV_INTERVAL_US = 250000

# Safety limit for a single incoming JSON message (bytes)
MAX_FRAME_BYTES = 262144


def create_allocator():
    return SmartElevatorAllocator(AlgoParams())


def dispatch_command(allocator, cmd, payload):
    """Route a decoded JSON command directly to ``SmartElevatorAllocator``.

    Runs identically on ESP32 MicroPython (WiFi or BLE) and inside the PC
    loopback/mock server.
    """
    c = cmd.strip().lstrip("/").lower()
    if payload is None:
        payload = {}

    if c == "health" or c == "":
        info = {"ok": True, "mode": MODE, "initialized": allocator.config is not None}
        if gc is not None and hasattr(gc, "mem_free"):
            info["mem_free"] = gc.mem_free()
        return info

    if c == "init":
        # Accept either {"config": <SimulationConfig>, "algo_params": {...}}
        # or a raw contract SimulationConfig dict {"seed": ..., "building": ...}.
        if "config" in payload:
            cfg_dict = payload["config"]
            ap = payload.get("algo_params")
        else:
            cfg_dict = payload
            ap = None
        if ap is not None:
            allocator.params = AlgoParams.from_dict(ap)
        cfg = SimulationConfig.from_dict(cfg_dict)
        allocator.init(cfg)
        if gc is not None:
            gc.collect()
        return {
            "ok": True,
            "building": cfg.building.name,
            "elevators": len(cfg.building.elevators),
        }

    if allocator.config is None:
        return {"ok": False, "error": "Allocator not initialized; call /init first"}

    if c == "allocate":
        req = Request.from_dict(payload)
        resp = allocator.allocate(req)
        out = resp.to_dict()
        out["ok"] = True
        out["debug"] = allocator.debug_info()
        return out

    if c == "state":
        st = ElevatorState.from_dict(payload)
        allocator.on_elevator_state_update(st)
        return {"ok": True}

    if c == "parking":
        eid = str(payload["elevator_id"])
        t = float(payload["time_s"])
        fl = allocator.get_parking_floor(eid, t)
        return {"ok": True, "floor": fl}

    return {"ok": False, "error": "Unknown command: " + str(cmd)}
