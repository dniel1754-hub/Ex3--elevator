"""MicroPython BLE GATT server (Nordic UART style) with MTU chunking.

Protocol:
  * PC writes UTF-8 JSON command lines terminated with ``\\n`` to RX char,
    split into chunks (default <= 180 bytes):
        {"cmd": "allocate", "payload": {"request_id": "R1", ...}}\\n
  * ESP32 reassembles incoming bytes up to ``\\n``, executes outside the BLE IRQ
    in the main loop via ``esp_config.dispatch_command``, and notifies the
    compact JSON response + ``\\n`` on TX char in <= ``BLE_CHUNK_SIZE`` chunks.
"""

import gc
import json
import struct
import time

try:
    import ubluetooth as bluetooth
except ImportError:
    try:
        import bluetooth
    except ImportError:
        bluetooth = None

import esp_config

_IRQ_CENTRAL_CONNECT = 1
_IRQ_CENTRAL_DISCONNECT = 2
_IRQ_GATTS_WRITE = 3
_IRQ_MTU_EXCHANGED = 21


def _build_adv_payload(name):
    """Minimal GAP advertising payload containing flags + Complete Local Name."""
    payload = bytearray()

    def _append(adv_type, value):
        payload.extend(struct.pack("BB", len(value) + 1, adv_type))
        payload.extend(value)

    _append(0x01, b"\x06")  # General discoverable, BR/EDR not supported
    _append(0x09, name.encode("utf-8"))
    return bytes(payload)


def chunk_frame(data_bytes, chunk_size):
    """Split ``data_bytes`` into slices of length <= ``chunk_size``."""
    if chunk_size < 1:
        chunk_size = 20
    out = []
    n = len(data_bytes)
    i = 0
    while i < n:
        out.append(data_bytes[i:i + chunk_size])
        i += chunk_size
    return out


class LineReassembler(object):
    """Lightweight bytearray line buffer for fragmented BLE GATT writes."""

    __slots__ = ("_buf", "max_bytes")

    def __init__(self, max_bytes=None):
        self._buf = bytearray()
        self.max_bytes = esp_config.MAX_FRAME_BYTES if max_bytes is None else max_bytes

    def feed(self, chunk):
        """Append ``chunk`` bytes and return a list of complete raw line bytes."""
        if not chunk:
            return []
        self._buf.extend(chunk)
        if len(self._buf) > self.max_bytes:
            self._buf = bytearray()
            raise ValueError("BLE frame exceeded max size (%d bytes)" % self.max_bytes)
        lines = []
        while True:
            idx = self._buf.find(b"\n")
            if idx < 0:
                break
            line = bytes(self._buf[:idx]).strip()
            self._buf = self._buf[idx + 1:]
            if line:
                lines.append(line)
        return lines

    def reset(self):
        self._buf = bytearray()


def process_raw_line(allocator, raw_line):
    """Decode one JSON command line, execute allocator, return encoded response + ``\\n``."""
    try:
        msg = json.loads(raw_line.decode("utf-8"))
        cmd = msg.get("cmd", "")
        payload = msg.get("payload", {})
        resp = esp_config.dispatch_command(allocator, cmd, payload)
    except Exception as exc:
        resp = {"ok": False, "error": str(exc)}
    return (json.dumps(resp) + "\n").encode("utf-8")


class BLEServer(object):
    """MicroPython GATT server queuing complete lines from IRQ to main loop."""

    def __init__(self, allocator):
        if bluetooth is None:
            raise RuntimeError("MicroPython bluetooth/ubluetooth module not available")
        self.allocator = allocator
        self.ble = bluetooth.BLE()
        self.ble.active(True)
        try:
            self.ble.config(mtu=esp_config.BLE_CHUNK_SIZE + 3)
        except Exception:
            pass
        self.ble.irq(self._irq)

        svc_uuid = bluetooth.UUID(esp_config.BLE_SERVICE_UUID)
        tx_char = (bluetooth.UUID(esp_config.BLE_TX_CHAR_UUID), bluetooth.FLAG_NOTIFY)
        rx_flags = bluetooth.FLAG_WRITE | bluetooth.FLAG_WRITE_NO_RESPONSE
        rx_char = (bluetooth.UUID(esp_config.BLE_RX_CHAR_UUID), rx_flags)
        services = ((svc_uuid, (tx_char, rx_char)),)
        ((self._tx_handle, self._rx_handle),) = self.ble.gatts_register_services(services)

        # Allow larger single writes when central negotiates higher MTU
        try:
            self.ble.gatts_set_buffer(self._rx_handle, esp_config.BLE_RX_BUF_BYTES, True)
        except Exception:
            pass

        self._conn_handle = None
        self._chunk_size = esp_config.BLE_CHUNK_SIZE
        self._reasm = LineReassembler()
        self._pending_lines = []
        self._adv_payload = _build_adv_payload(esp_config.BLE_DEVICE_NAME)
        self._advertise()

    def _advertise(self):
        esp_config.set_led(0, 0, 30)  # blue: BLE advertising
        print("[BLE] Advertising as", esp_config.BLE_DEVICE_NAME)
        self.ble.gap_advertise(esp_config.BLE_ADV_INTERVAL_US, adv_data=self._adv_payload)

    def _irq(self, event, data):
        if event == _IRQ_CENTRAL_CONNECT:
            self._conn_handle = data[0]
            self._reasm.reset()
            esp_config.set_led(0, 30, 0)  # green: central connected
            print("[BLE] Central connected, handle =", self._conn_handle)
        elif event == _IRQ_CENTRAL_DISCONNECT:
            print("[BLE] Central disconnected")
            self._conn_handle = None
            self._reasm.reset()
            self._pending_lines = []
            self._advertise()
        elif event == _IRQ_MTU_EXCHANGED:
            mtu = data[1]
            if mtu > 23:
                usable = mtu - 3
                if usable < self._chunk_size:
                    self._chunk_size = usable
            print("[BLE] MTU exchanged:", mtu, "chunk:", self._chunk_size)
        elif event == _IRQ_GATTS_WRITE:
            conn_handle, value_handle = data
            if value_handle == self._rx_handle:
                raw = self.ble.gatts_read(self._rx_handle)
                try:
                    lines = self._reasm.feed(raw)
                    for ln in lines:
                        self._pending_lines.append((conn_handle, ln))
                except ValueError as exc:
                    err = (json.dumps({"ok": False, "error": str(exc)}) + "\n").encode("utf-8")
                    self._pending_lines.append((conn_handle, b"__ERR__" + err))

    def _notify_chunked(self, conn_handle, frame):
        for piece in chunk_frame(frame, self._chunk_size):
            if self._conn_handle is None:
                return
            for _attempt in range(5):
                try:
                    self.ble.gatts_notify(conn_handle, self._tx_handle, piece)
                    break
                except OSError:
                    time.sleep_ms(15) if hasattr(time, "sleep_ms") else time.sleep(0.015)
            time.sleep_ms(5) if hasattr(time, "sleep_ms") else time.sleep(0.005)

    def serve_forever(self):
        print("[BLE] GATT server ready (chunk size <= %d bytes)" % self._chunk_size)
        handled = 0
        while True:
            if self._pending_lines:
                conn_handle, raw = self._pending_lines.pop(0)
                try:
                    if raw.startswith(b"__ERR__"):
                        resp_frame = raw[7:]
                    else:
                        resp_frame = process_raw_line(self.allocator, raw)
                    self._notify_chunked(conn_handle, resp_frame)
                except Exception as exc:
                    print("[BLE] command error:", exc)
                handled += 1
                if handled % 50 == 0:
                    gc.collect()
            else:
                time.sleep_ms(2) if hasattr(time, "sleep_ms") else time.sleep(0.002)


def run(allocator):
    server = BLEServer(allocator)
    server.serve_forever()
