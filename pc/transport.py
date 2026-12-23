"""PC-side wireless transport layer & proxy allocator for ESP32 HIL integration.

Provides:
  * ``encode_frame``, ``chunk_bytes``, ``FrameReassembler`` (``\\n``-delimited JSON chunking)
  * ``ESP32Transport`` abstract interface (``connect``, ``send_command``, ``disconnect``)
  * ``WiFiHttpTransport`` (HTTP ``POST`` to ``/init``, ``/allocate``, ``/state``, ``/parking``)
  * ``BLETransport`` (``bleak`` GATT client with MTU chunking/reassembly)
  * ``LoopbackTransport`` (hardware-free full framing/chunking round-trip via local ESP32 dispatcher)
  * ``ESP32MockHttpServer`` (local HTTP server emulating ``esp32/wifi_server.py``)
  * ``ESP32ProxyAllocator`` (implements :class:`shared.allocator.ElevatorAllocator`)
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from abc import ABC, abstractmethod
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

import httpx

from shared.allocator import AlgoParams, ElevatorAllocator, SmartElevatorAllocator
from shared.models import ElevatorState, Request, Response, SimulationConfig

# Nordic UART Service UUIDs — must match esp32/esp_config.py
BLE_SERVICE_UUID = "6E400001-B5A3-F393-E0A9-E50E24DCCA9E"
BLE_RX_CHAR_UUID = "6E400002-B5A3-F393-E0A9-E50E24DCCA9E"
BLE_TX_CHAR_UUID = "6E400003-B5A3-F393-E0A9-E50E24DCCA9E"
DEFAULT_BLE_CHUNK_SIZE = 180
MAX_FRAME_BYTES = 512 * 1024


class TransportError(RuntimeError):
    """Raised on wireless communication, framing, timeout, or remote errors."""


# ---------------------------------------------------------------------------
# Wire framing & BLE MTU chunking helpers
# ---------------------------------------------------------------------------
def encode_frame(obj: dict[str, Any]) -> bytes:
    """Encode dict as compact UTF-8 JSON line terminated with ``\\n``."""
    return (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")


def chunk_bytes(data: bytes, chunk_size: int = DEFAULT_BLE_CHUNK_SIZE) -> list[bytes]:
    """Split ``data`` into sequential chunks of at most ``chunk_size`` bytes."""
    if chunk_size <= 0:
        raise ValueError("chunk_size must be >= 1")
    return [data[i : i + chunk_size] for i in range(0, len(data), chunk_size)]


class FrameReassembler:
    """Incremental ``\\n``-delimited JSON frame reassembler."""

    def __init__(self, max_buffer_bytes: int = MAX_FRAME_BYTES):
        self._buf = bytearray()
        self.max_buffer_bytes = max_buffer_bytes

    def feed(self, chunk: bytes) -> list[dict[str, Any]]:
        if not chunk:
            return []
        self._buf.extend(chunk)
        if len(self._buf) > self.max_buffer_bytes:
            self._buf.clear()
            raise TransportError(f"Frame exceeded max buffer size ({self.max_buffer_bytes} bytes)")
        messages: list[dict[str, Any]] = []
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                break
            raw = bytes(self._buf[:nl]).strip()
            del self._buf[: nl + 1]
            if not raw:
                continue
            try:
                decoded = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise TransportError(f"Malformed JSON frame: {exc}") from exc
            if not isinstance(decoded, dict):
                raise TransportError(f"Expected JSON object frame, got {type(decoded).__name__}")
            messages.append(decoded)
        return messages

    def pending_bytes(self) -> int:
        return len(self._buf)

    def clear(self) -> None:
        self._buf.clear()


def _import_esp_dispatch():
    """Import ``dispatch_command`` directly from ``esp32/esp_config.py``."""
    esp_dir = str(Path(__file__).resolve().parent.parent / "esp32")
    if esp_dir not in sys.path:
        sys.path.insert(0, esp_dir)
    import esp_config  # type: ignore[import-not-found]

    return esp_config.dispatch_command


# ---------------------------------------------------------------------------
# Transport ABC
# ---------------------------------------------------------------------------
class ESP32Transport(ABC):
    """Abstract wireless bridge between PC simulator and ESP32 controller."""

    def __init__(self) -> None:
        self.commands_sent: int = 0
        self.bytes_tx: int = 0
        self.bytes_rx: int = 0
        self.total_rtt_ms: float = 0.0

    @abstractmethod
    def connect(self) -> None:
        ...

    @abstractmethod
    def send_command(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        ...

    @abstractmethod
    def disconnect(self) -> None:
        ...

    def stats(self) -> dict[str, Any]:
        avg = self.total_rtt_ms / self.commands_sent if self.commands_sent else 0.0
        return {
            "commands_sent": self.commands_sent,
            "bytes_tx": self.bytes_tx,
            "bytes_rx": self.bytes_rx,
            "avg_rtt_ms": round(avg, 3),
        }

    def __enter__(self) -> "ESP32Transport":
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.disconnect()


# ---------------------------------------------------------------------------
# WiFi HTTP transport
# ---------------------------------------------------------------------------
class WiFiHttpTransport(ESP32Transport):
    """HTTP JSON transport targeting ``esp32/wifi_server.py``."""

    def __init__(self, base_url: str, timeout_s: float = 5.0):
        super().__init__()
        self.base_url = base_url.rstrip("/")
        self.timeout_s = float(timeout_s)
        self._client: Optional[httpx.Client] = None

    def connect(self) -> None:
        if self._client is None:
            self._client = httpx.Client(base_url=self.base_url, timeout=self.timeout_s)

    def send_command(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self._client is None:
            self.connect()
        assert self._client is not None
        ep = "/" + endpoint.lstrip("/")
        raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        t0 = time.perf_counter()
        try:
            if ep == "/health" and not payload:
                resp = self._client.get(ep, headers={"Connection": "close"})
            else:
                resp = self._client.post(
                    ep,
                    content=raw_body,
                    headers={"Content-Type": "application/json", "Connection": "close"},
                )
        except httpx.HTTPError as exc:
            raise TransportError(f"HTTP error calling {self.base_url}{ep}: {exc}") from exc
        rtt_ms = (time.perf_counter() - t0) * 1000.0

        self.commands_sent += 1
        self.bytes_tx += len(raw_body)
        self.bytes_rx += len(resp.content)
        self.total_rtt_ms += rtt_ms

        try:
            data = resp.json()
        except ValueError as exc:
            raise TransportError(f"Invalid JSON response ({resp.status_code}): {resp.text[:200]}") from exc
        if resp.status_code >= 400 or data.get("ok") is False:
            raise TransportError(f"ESP32 error on {ep} ({resp.status_code}): {data.get('error', data)}")
        return data

    def disconnect(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None


# ---------------------------------------------------------------------------
# BLE GATT transport (bleak + MTU chunking)
# ---------------------------------------------------------------------------
class BLETransport(ESP32Transport):
    """BLE GATT transport using ``bleak`` with ``\\n``-delimited MTU chunking."""

    def __init__(
        self,
        address: Optional[str] = None,
        device_name: str = "SmartElevatorESP32",
        *,
        rx_uuid: str = BLE_RX_CHAR_UUID,
        tx_uuid: str = BLE_TX_CHAR_UUID,
        chunk_size: int = DEFAULT_BLE_CHUNK_SIZE,
        timeout_s: float = 10.0,
        scan_timeout_s: float = 6.0,
    ):
        super().__init__()
        self.address = address
        self.device_name = device_name
        self.rx_uuid = rx_uuid
        self.tx_uuid = tx_uuid
        self.chunk_size = int(chunk_size)
        self.timeout_s = float(timeout_s)
        self.scan_timeout_s = float(scan_timeout_s)

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._client: Any = None
        self._reasm = FrameReassembler()
        self._resp_queue: Optional[asyncio.Queue] = None

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is not None and self._loop.is_running():
            return self._loop
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def _runner():
            asyncio.set_event_loop(loop)
            ready.set()
            loop.run_forever()

        t = threading.Thread(target=_runner, name="esp32-ble-loop", daemon=True)
        t.start()
        ready.wait(timeout=5.0)
        self._loop = loop
        self._thread = t
        return loop

    def _run_coro(self, coro):
        loop = self._ensure_loop()
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return fut.result(timeout=self.timeout_s + self.scan_timeout_s)

    def _on_notify(self, _sender: Any, data: bytearray) -> None:
        self.bytes_rx += len(data)
        try:
            frames = self._reasm.feed(bytes(data))
        except TransportError as exc:
            if self._resp_queue is not None:
                self._resp_queue.put_nowait({"ok": False, "error": str(exc)})
            return
        if self._resp_queue is not None:
            for f in frames:
                self._resp_queue.put_nowait(f)

    async def _async_connect(self) -> None:
        try:
            from bleak import BleakClient, BleakScanner
        except ImportError as exc:
            raise TransportError("bleak is not installed; run `pip install bleak`") from exc

        target = self.address
        if not target:
            dev = await BleakScanner.find_device_by_name(self.device_name, timeout=self.scan_timeout_s)
            if dev is None:
                raise TransportError(f"BLE device '{self.device_name}' not found within {self.scan_timeout_s}s")
            target = dev

        self._reasm.clear()
        self._resp_queue = asyncio.Queue()
        client = BleakClient(target, timeout=self.timeout_s)
        await client.connect()
        # Respect negotiated MTU when smaller than configured chunk_size
        mtu = getattr(client, "mtu_size", None)
        if isinstance(mtu, int) and mtu > 23:
            self.chunk_size = min(self.chunk_size, mtu - 3)
        await client.start_notify(self.tx_uuid, self._on_notify)
        self._client = client

    async def _async_send(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self._client is None or self._resp_queue is None:
            raise TransportError("BLETransport is not connected")
        frame = encode_frame({"cmd": endpoint.lstrip("/"), "payload": payload})
        chunks = chunk_bytes(frame, self.chunk_size)
        t0 = time.perf_counter()
        for ch in chunks:
            await self._client.write_gatt_char(self.rx_uuid, ch, response=True)
            self.bytes_tx += len(ch)
        try:
            resp = await asyncio.wait_for(self._resp_queue.get(), timeout=self.timeout_s)
        except asyncio.TimeoutError as exc:
            raise TransportError(f"BLE response timeout on {endpoint}") from exc
        self.commands_sent += 1
        self.total_rtt_ms += (time.perf_counter() - t0) * 1000.0
        if resp.get("ok") is False:
            raise TransportError(f"ESP32 BLE error on {endpoint}: {resp.get('error')}")
        return resp

    async def _async_disconnect(self) -> None:
        if self._client is not None:
            try:
                await self._client.stop_notify(self.tx_uuid)
            except Exception:  # noqa: BLE001
                pass
            try:
                await self._client.disconnect()
            except Exception:  # noqa: BLE001
                pass
            self._client = None

    def connect(self) -> None:
        self._run_coro(self._async_connect())

    def send_command(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self._client is None:
            self.connect()
        return self._run_coro(self._async_send(endpoint, payload))

    def disconnect(self) -> None:
        if self._loop is not None and self._loop.is_running():
            try:
                self._run_coro(self._async_disconnect())
            finally:
                self._loop.call_soon_threadsafe(self._loop.stop)
                if self._thread is not None:
                    self._thread.join(timeout=2.0)
        self._loop = None
        self._thread = None


# ---------------------------------------------------------------------------
# Hardware-free loopback & local mock HTTP server
# ---------------------------------------------------------------------------
class LoopbackTransport(ESP32Transport):
    """In-process transport exercising real JSON framing, BLE MTU chunking,
    ``FrameReassembler`` and the actual ``esp32/esp_config.py`` dispatcher."""

    def __init__(self, chunk_size: int = DEFAULT_BLE_CHUNK_SIZE, allocator: Optional[SmartElevatorAllocator] = None):
        super().__init__()
        self.chunk_size = int(chunk_size)
        self.remote_allocator = allocator if allocator is not None else SmartElevatorAllocator()
        self._dispatch = _import_esp_dispatch()
        self._rx_reasm = FrameReassembler()
        self._tx_reasm = FrameReassembler()
        self.connected = False
        self.chunks_tx = 0
        self.chunks_rx = 0

    def connect(self) -> None:
        self._rx_reasm.clear()
        self._tx_reasm.clear()
        self.connected = True

    def send_command(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.connected:
            self.connect()
        t0 = time.perf_counter()
        tx_frame = encode_frame({"cmd": endpoint.lstrip("/"), "payload": payload})
        tx_chunks = chunk_bytes(tx_frame, self.chunk_size)
        self.bytes_tx += len(tx_frame)
        self.chunks_tx += len(tx_chunks)

        # Simulate ESP32 side reassembling chunk-by-chunk
        decoded_cmds: list[dict[str, Any]] = []
        for ch in tx_chunks:
            decoded_cmds.extend(self._rx_reasm.feed(ch))
        if len(decoded_cmds) != 1:
            raise TransportError(f"Expected 1 command frame, got {len(decoded_cmds)}")
        msg = decoded_cmds[0]
        raw_resp = self._dispatch(self.remote_allocator, msg["cmd"], msg.get("payload", {}))

        # Simulate ESP32 chunking the response back to PC
        rx_frame = encode_frame(raw_resp)
        rx_chunks = chunk_bytes(rx_frame, self.chunk_size)
        self.bytes_rx += len(rx_frame)
        self.chunks_rx += len(rx_chunks)
        decoded_resps: list[dict[str, Any]] = []
        for ch in rx_chunks:
            decoded_resps.extend(self._tx_reasm.feed(ch))
        if len(decoded_resps) != 1:
            raise TransportError(f"Expected 1 response frame, got {len(decoded_resps)}")

        self.commands_sent += 1
        self.total_rtt_ms += (time.perf_counter() - t0) * 1000.0
        resp = decoded_resps[0]
        if resp.get("ok") is False:
            raise TransportError(f"Loopback ESP32 error on {endpoint}: {resp.get('error')}")
        return resp

    def disconnect(self) -> None:
        self.connected = False


class ESP32MockHttpServer:
    """Local HTTP server emulating ``esp32/wifi_server.py`` for PC testing."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0):
        self.host = host
        self.allocator = SmartElevatorAllocator()
        dispatch = _import_esp_dispatch()
        lock = threading.Lock()
        allocator_ref = self.allocator

        class Handler(BaseHTTPRequestHandler):
            def _send(self, code: int, obj: dict[str, Any]) -> None:
                data = json.dumps(obj, separators=(",", ":")).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                if self.path in ("/", "/health"):
                    with lock:
                        self._send(200, dispatch(allocator_ref, "health", {}))
                else:
                    self._send(404, {"ok": False, "error": "Not found"})

            def do_POST(self) -> None:  # noqa: N802
                cmd = self.path.split("?", 1)[0].lstrip("/")
                if cmd not in ("init", "allocate", "state", "parking", "health"):
                    self._send(404, {"ok": False, "error": f"Unknown route: {self.path}"})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except ValueError as exc:
                    self._send(400, {"ok": False, "error": str(exc)})
                    return
                with lock:
                    res = dispatch(allocator_ref, cmd, payload)
                self._send(200 if res.get("ok", True) else 400, res)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return  # silent by default

        self._server = ThreadingHTTPServer((host, port), Handler)
        self.port: int = self._server.server_address[1]
        self.base_url: str = f"http://{host}:{self.port}"
        self._thread: Optional[threading.Thread] = None

    def start(self) -> "ESP32MockHttpServer":
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        self._server.serve_forever()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def __enter__(self) -> "ESP32MockHttpServer":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


# ---------------------------------------------------------------------------
# Proxy allocator wrapping any ESP32Transport
# ---------------------------------------------------------------------------
class ESP32ProxyAllocator(ElevatorAllocator):
    """Drop-in ``ElevatorAllocator`` forwarding all protocol messages to an ESP32."""

    name = "esp32"

    def __init__(self, transport: ESP32Transport, params: Optional[AlgoParams] = None, send_algo_params: bool = True):
        super().__init__(params=params)
        self.transport = transport
        self.send_algo_params = send_algo_params
        self._last_debug: dict[str, Any] = {}

    def init(self, config: SimulationConfig) -> None:
        super().init(config)
        self._last_debug = {}
        payload: dict[str, Any] = {"config": config.to_dict(extensions=True)}
        if self.send_algo_params:
            payload["algo_params"] = self.params.to_dict()
        self.transport.send_command("/init", payload)

    def allocate(self, request: Request) -> Response:
        self._remember(request)
        data = self.transport.send_command("/allocate", request.to_dict())
        if isinstance(data.get("debug"), dict):
            self._last_debug = data["debug"]
        return Response(data["request_id"], data["elevator_id"])

    def on_elevator_state_update(self, state: ElevatorState) -> None:
        self.transport.send_command("/state", state.to_dict())

    def get_parking_floor(self, elevator_id: str, time_s: float) -> Optional[int]:
        data = self.transport.send_command("/parking", {"elevator_id": elevator_id, "time_s": time_s})
        fl = data.get("floor")
        return None if fl is None else int(fl)

    def debug_info(self) -> dict[str, Any]:
        info = dict(self._last_debug)
        info["transport"] = self.transport.stats()
        return info
