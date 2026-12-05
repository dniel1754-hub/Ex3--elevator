"""ESP32 MicroPython boot entrypoint.

Deployment layout on ESP32 flash root:
    /shared/__init__.py
    /shared/models.py
    /shared/physics.py
    /shared/allocator.py
    /esp_config.py
    /wifi_server.py
    /ble_server.py
    /main.py

Only the selected wireless transport (``esp_config.MODE`` = ``"WIFI"`` or ``"BLE"``)
is imported and activated per boot so WiFi and BLE never compete for ESP32 RAM.
"""

import gc
import esp_config


def main():
    mode = str(esp_config.MODE).strip().upper()
    allocator = esp_config.create_allocator()
    gc.collect()
    print("[BOOT] Smart Elevator ESP32 starting in MODE =", mode)
    if mode == "WIFI":
        import wifi_server

        wifi_server.run(allocator)
    elif mode == "BLE":
        import ble_server

        ble_server.run(allocator)
    else:
        raise ValueError("Unsupported MODE in esp_config.py: %r (use 'WIFI' or 'BLE')" % (mode,))


if __name__ == "__main__":
    main()
