import sys
from pathlib import Path

import pytest

from conftest import ROOT, make_config_dict
from pc.config_loader import ConfigLoader, ContractValidator
from pc.generator import RequestGenerator
from pc.simulator import DESSimulator
from pc.transport import (
    ESP32MockHttpServer,
    ESP32ProxyAllocator,
    FrameReassembler,
    LoopbackTransport,
    TransportError,
    WiFiHttpTransport,
    chunk_bytes,
    encode_frame,
)
from shared.allocator import AlgoParams, SmartElevatorAllocator
from shared.models import ElevatorState, Request


# ---------------- BLE chunking & reassembly ----------------
def test_chunk_and_reassemble_large_config(ariel_dict):
    # Big 12-elevator SimulationConfig exceeding typical 180-byte BLE MTU many times over
    big_cfg = make_config_dict(m=12, lo=-3, hi=40, seed=99)
    frame = encode_frame({"cmd": "init", "payload": {"config": big_cfg}})
    assert len(frame) > 2500

    chunks = chunk_bytes(frame, chunk_size=180)
    assert len(chunks) >= 14
    assert all(len(c) <= 180 for c in chunks)

    reasm = FrameReassembler()
    out = []
    for i, ch in enumerate(chunks):
        got = reasm.feed(ch)
        if i < len(chunks) - 1:
            assert got == []
        out.extend(got)
    assert len(out) == 1
    assert out[0]["cmd"] == "init"
    assert out[0]["payload"]["config"] == big_cfg
    assert reasm.pending_bytes() == 0


def test_reassembler_handles_multiple_frames_and_tiny_chunks():
    f1 = encode_frame({"a": 1})
    f2 = encode_frame({"b": "hello\nworld"})  # escaped newline inside JSON string
    combined = b"\n" + f1 + b"\n" + f2

    reasm = FrameReassembler()
    got = []
    for ch in chunk_bytes(combined, chunk_size=3):  # extreme 3-byte splits
        got.extend(reasm.feed(ch))
    assert got == [{"a": 1}, {"b": "hello\nworld"}]


def test_reassembler_rejects_malformed_and_oversize():
    reasm = FrameReassembler(max_buffer_bytes=32)
    with pytest.raises(TransportError):
        reasm.feed(b"x" * 40)
    assert reasm.pending_bytes() == 0

    reasm2 = FrameReassembler()
    with pytest.raises(TransportError):
        reasm2.feed(b"{bad json}\n")


def test_esp32_ble_server_line_reassembler_and_processor(ariel_dict):
    esp_dir = str(Path(ROOT) / "esp32")
    if esp_dir not in sys.path:
        sys.path.insert(0, esp_dir)
    import ble_server  # type: ignore[import-not-found]
    import esp_config  # type: ignore[import-not-found]

    alloc = esp_config.create_allocator()
    reasm = ble_server.LineReassembler()
    init_frame = encode_frame({"cmd": "init", "payload": ariel_dict})
    lines = []
    for ch in ble_server.chunk_frame(init_frame, 64):
        lines.extend(reasm.feed(ch))
    assert len(lines) == 1
    resp_bytes = ble_server.process_raw_line(alloc, lines[0])
    assert resp_bytes.endswith(b"\n")

    pc_reasm = FrameReassembler()
    resp = pc_reasm.feed(resp_bytes)[0]
    assert resp["ok"] is True and resp["building"] == "Ariel Tower"

    req_line = encode_frame({"cmd": "allocate", "payload": {"request_id": "R1", "time_s": 1.0, "src": 0, "dst": 15}})
    alloc_resp = pc_reasm.feed(ble_server.process_raw_line(alloc, req_line.strip()))[0]
    assert alloc_resp["ok"] is True
    assert alloc_resp["request_id"] == "R1"
    assert alloc_resp["elevator_id"] in {"E1", "E2", "E4"}


# ---------------- LoopbackTransport (BLE-style framing end-to-end) ----------------
def test_loopback_proxy_matches_local_smart_allocator(ariel_config):
    reqs = RequestGenerator(ariel_config).generate(num_requests=40, duration_s=180.0, scenario="morning_rush")
    params = AlgoParams(alpha=1.5, gamma_max=2.0)

    local_res = DESSimulator(ariel_config, SmartElevatorAllocator(params), reqs, enable_idle_parking=True).run()

    with LoopbackTransport(chunk_size=120) as tr:
        proxy = ESP32ProxyAllocator(tr, params=AlgoParams.from_dict(params.to_dict()))
        remote_res = DESSimulator(ariel_config, proxy, reqs, enable_idle_parking=True).run()
        assert tr.chunks_tx > tr.commands_sent  # confirms multi-chunk fragmentation actually happened
        assert tr.commands_sent > 40

    assert remote_res.output_rows == local_res.output_rows
    assert ContractValidator.output_errors(remote_res.output_rows, reqs, ariel_config) == []


# ---------------- WiFiHttpTransport + local mock HTTP server ----------------
def test_wifi_http_transport_round_trip_matches_local(ariel_config):
    reqs = RequestGenerator(ariel_config).generate(num_requests=30, duration_s=150.0, scenario="conference_hotspot")
    local_res = DESSimulator(ariel_config, SmartElevatorAllocator(), reqs, enable_idle_parking=True).run()

    with ESP32MockHttpServer() as srv:
        with WiFiHttpTransport(srv.base_url, timeout_s=5.0) as tr:
            health = tr.send_command("/health", {})
            assert health["ok"] is True and health["initialized"] is False

            proxy = ESP32ProxyAllocator(tr)
            remote_res = DESSimulator(ariel_config, proxy, reqs, enable_idle_parking=True).run()

            dbg = proxy.debug_info()
            assert dbg["transport"]["commands_sent"] > 30
            assert dbg["transport"]["bytes_tx"] > 0

    assert remote_res.output_rows == local_res.output_rows
    assert ContractValidator.output_errors(remote_res.output_rows, reqs, ariel_config) == []


def test_wifi_http_transport_error_before_init():
    with ESP32MockHttpServer() as srv:
        with WiFiHttpTransport(srv.base_url) as tr:
            with pytest.raises(TransportError, match="not initialized"):
                tr.send_command("/allocate", {"request_id": "R1", "time_s": 0.0, "src": 0, "dst": 5})


def test_esp32_wifi_server_socket_handler_directly(ariel_dict):
    """Exercise esp32/wifi_server.py's raw MicroPython socket HTTP handler with fragmented recv()."""
    import json

    esp_dir = str(Path(ROOT) / "esp32")
    if esp_dir not in sys.path:
        sys.path.insert(0, esp_dir)
    import esp_config  # type: ignore[import-not-found]
    import wifi_server  # type: ignore[import-not-found]

    class _FakeSocket:
        def __init__(self, data: bytes, max_read: int = 37):
            self._in = data
            self._pos = 0
            self._max = max_read
            self.sent = bytearray()
            self.timeout = None

        def settimeout(self, t):
            self.timeout = t

        def recv(self, n):
            k = min(n, self._max, len(self._in) - self._pos)
            if k <= 0:
                return b""
            chunk = self._in[self._pos : self._pos + k]
            self._pos += k
            return chunk

        def send(self, data):
            b = bytes(data)[:29]  # force multi-send loop
            self.sent.extend(b)
            return len(b)

    alloc = esp_config.create_allocator()
    body = json.dumps(ariel_dict).encode("utf-8")
    raw_req = (
        f"POST /init HTTP/1.1\r\nHost: esp32\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    ).encode("utf-8") + body
    sock = _FakeSocket(raw_req)
    wifi_server.handle_connection(sock, alloc)
    out = bytes(sock.sent)
    assert out.startswith(b"HTTP/1.1 200 OK\r\n")
    resp = json.loads(out.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
    assert resp["ok"] is True and resp["elevators"] == 4

    # Follow-up /allocate request
    alloc_body = json.dumps({"request_id": "R1", "time_s": 2.0, "src": 0, "dst": 12}).encode("utf-8")
    sock2 = _FakeSocket(
        (
            f"POST /allocate HTTP/1.1\r\nContent-Length: {len(alloc_body)}\r\n\r\n"
        ).encode("utf-8")
        + alloc_body
    )
    wifi_server.handle_connection(sock2, alloc)
    resp2 = json.loads(bytes(sock2.sent).split(b"\r\n\r\n", 1)[1].decode("utf-8"))
    assert resp2["ok"] is True and resp2["request_id"] == "R1" and resp2["elevator_id"] in {"E1", "E2", "E4"}


def test_esp32_files_syntax_compile():
    import py_compile

    esp_dir = Path(ROOT) / "esp32"
    for name in ("esp_config.py", "wifi_server.py", "ble_server.py", "main.py"):
        py_compile.compile(str(esp_dir / name), doraise=True)
