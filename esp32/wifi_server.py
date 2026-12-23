"""Lightweight MicroPython HTTP server for ESP32 WiFi mode.

Endpoints:
  GET  /health   -> status + free RAM
  POST /init     -> initialize SmartElevatorAllocator with SimulationConfig
  POST /allocate -> allocate one Request -> Response JSON
  POST /state    -> apply ElevatorState synchronization update
  POST /parking  -> query optional idle parking floor
"""

import gc
import json
import socket
import time

try:
    import network
except ImportError:
    network = None

import esp_config

_STATUS_TEXT = {
    200: "OK",
    400: "Bad Request",
    404: "Not Found",
    413: "Payload Too Large",
    500: "Internal Server Error",
}


def connect_wifi():
    """Connect to configured WiFi STA; optionally start SoftAP on failure."""
    if network is None:
        print("[WiFi] network module unavailable (running on desktop CPython)")
        return "127.0.0.1"

    # Ensure AP is off before STA connection attempt
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    if not wlan.isconnected() and esp_config.WIFI_SSID and esp_config.WIFI_SSID != "YOUR_WIFI_SSID":
        print("[WiFi] Connecting to", esp_config.WIFI_SSID)
        wlan.connect(esp_config.WIFI_SSID, esp_config.WIFI_PASSWORD)
        deadline = time.time() + esp_config.WIFI_CONNECT_TIMEOUT_S
        while not wlan.isconnected() and time.time() < deadline:
            time.sleep(0.25)

    if wlan.isconnected():
        ip = wlan.ifconfig()[0]
        print("[WiFi] STA connected, IP:", ip)
        return ip

    wlan.active(False)
    if esp_config.WIFI_AP_FALLBACK:
        ap = network.WLAN(network.AP_IF)
        ap.active(False)
        ap.active(True)
        # Explicit IP/subnet/gateway/DNS avoids Windows DHCP drops on 0.0.0.0 DNS
        try:
            ap.ifconfig(("192.168.4.1", "255.255.255.0", "192.168.4.1", "192.168.4.1"))
        except Exception:
            pass
        # Disable modem power-save & lower TX power for rock-solid ESP32-C6-Zero SoftAP
        pm_none = getattr(ap, "PM_NONE", getattr(network.WLAN, "PM_NONE", None))
        if pm_none is not None:
            try:
                ap.config(pm=pm_none)
            except Exception:
                pass
        txp = getattr(esp_config, "WIFI_AP_TXPOWER", None)
        if txp is not None:
            try:
                ap.config(txpower=txp)
            except Exception:
                pass
        ch = getattr(esp_config, "WIFI_AP_CHANNEL", 6)
        sec = getattr(network, "AUTH_WPA2_PSK", getattr(network, "AUTH_WPA_WPA2_PSK", None))
        configured = False
        if sec is not None:
            for kw in (
                {"ssid": esp_config.WIFI_AP_SSID, "key": esp_config.WIFI_AP_PASSWORD, "security": sec, "channel": ch},
                {"ssid": esp_config.WIFI_AP_SSID, "key": esp_config.WIFI_AP_PASSWORD, "security": sec},
                {"ssid": esp_config.WIFI_AP_SSID, "password": esp_config.WIFI_AP_PASSWORD, "authmode": sec},
                {"essid": esp_config.WIFI_AP_SSID, "password": esp_config.WIFI_AP_PASSWORD, "authmode": sec},
            ):
                try:
                    ap.config(**kw)
                    configured = True
                    break
                except (TypeError, ValueError):
                    pass
        if not configured:
            try:
                ap.config(ssid=esp_config.WIFI_AP_SSID, password=esp_config.WIFI_AP_PASSWORD)
            except (TypeError, ValueError):
                ap.config(essid=esp_config.WIFI_AP_SSID, password=esp_config.WIFI_AP_PASSWORD)
        ip = ap.ifconfig()[0]
        print("[WiFi] SoftAP active:", esp_config.WIFI_AP_SSID, "IP:", ip)
        return ip

    raise RuntimeError("WiFi connection failed and WIFI_AP_FALLBACK is False")


def _decode_utf8(raw):
    try:
        return raw.decode("utf-8")
    except Exception:
        return "".join(chr(b) if b < 128 else "?" for b in raw)


def _read_http_request(conn):
    """Read HTTP/1.x request line, headers, and full Content-Length body."""
    buf = bytearray()
    header_end = -1
    while header_end < 0:
        chunk = conn.recv(1024)
        if not chunk:
            return None, None, None
        buf.extend(chunk)
        if len(buf) > 16384 and b"\r\n\r\n" not in buf:
            raise ValueError("HTTP headers too large")
        header_end = buf.find(b"\r\n\r\n")

    head_raw = _decode_utf8(bytes(buf[:header_end]))
    body = bytearray(buf[header_end + 4:])

    lines = head_raw.split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) < 2:
        raise ValueError("Malformed HTTP request line")
    method = parts[0].upper()
    path = parts[1].split("?", 1)[0]

    content_len = 0
    for line in lines[1:]:
        idx = line.find(":")
        if idx > 0:
            k = line[:idx].strip().lower()
            if k == "content-length":
                content_len = int(line[idx + 1:].strip())

    if content_len > esp_config.MAX_FRAME_BYTES:
        return method, path, None  # caller sends 413

    while len(body) < content_len:
        rem = content_len - len(body)
        chunk = conn.recv(1024 if rem > 1024 else rem)
        if not chunk:
            break
        body.extend(chunk)

    return method, path, bytes(body[:content_len])


def _send_json(conn, status_code, obj):
    payload = json.dumps(obj).encode("utf-8")
    reason = _STATUS_TEXT.get(status_code, "Error")
    header = (
        "HTTP/1.1 %d %s\r\n"
        "Content-Type: application/json\r\n"
        "Content-Length: %d\r\n"
        "Connection: close\r\n\r\n" % (status_code, reason, len(payload))
    ).encode("utf-8")
    _sendall(conn, header)
    _sendall(conn, payload)


def _sendall(conn, data):
    view = memoryview(data)
    sent = 0
    total = len(data)
    while sent < total:
        n = conn.send(view[sent:])
        if not n:
            raise OSError("Socket closed during send")
        sent += n


def _try_send_json(conn, status_code, obj):
    try:
        _send_json(conn, status_code, obj)
    except OSError:
        pass


def handle_connection(conn, allocator):
    try:
        conn.settimeout(5.0)
        method, path, body = _read_http_request(conn)
        if method is None:
            return
        if body is None:
            _try_send_json(conn, 413, {"ok": False, "error": "Payload too large"})
            return

        if method == "GET" and path in ("/", "/health"):
            _try_send_json(conn, 200, esp_config.dispatch_command(allocator, "health", {}))
            return

        if method != "POST":
            _try_send_json(conn, 404, {"ok": False, "error": "Use POST for " + path})
            return

        cmd = path.lstrip("/")
        if cmd not in ("init", "allocate", "state", "parking", "health"):
            _try_send_json(conn, 404, {"ok": False, "error": "Unknown route: " + path})
            return

        payload = json.loads(body.decode("utf-8")) if body else {}
        result = esp_config.dispatch_command(allocator, cmd, payload)
        code = 200 if result.get("ok", True) else 400
        _try_send_json(conn, code, result)
    except OSError:
        # Client disconnected or speculative browser socket timed out — ignore cleanly
        return
    except ValueError as exc:
        _try_send_json(conn, 400, {"ok": False, "error": str(exc)})
    except Exception as exc:
        _try_send_json(conn, 500, {"ok": False, "error": str(exc)})


def run(allocator, host=None, port=None, connect=True):
    """Start blocking HTTP server bound to ``host:port``."""
    esp_config.set_led(0, 0, 30)  # blue: starting WiFi
    ip = connect_wifi() if connect else "127.0.0.1"
    bind_host = esp_config.HTTP_HOST if host is None else host
    bind_port = esp_config.HTTP_PORT if port is None else port

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    addr = socket.getaddrinfo(bind_host, bind_port)[0][-1]
    srv.bind(addr)
    srv.listen(4)
    esp_config.set_led(0, 30, 0)  # green: HTTP API ready
    print("[HTTP] Smart Elevator API listening on http://%s:%d" % (ip, bind_port))

    req_count = 0
    try:
        while True:
            try:
                conn, _peer = srv.accept()
            except OSError:
                continue
            try:
                handle_connection(conn, allocator)
            except Exception as exc:
                print("[HTTP] handler error:", exc)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
            req_count += 1
            if req_count % 50 == 0:
                gc.collect()
    finally:
        srv.close()
