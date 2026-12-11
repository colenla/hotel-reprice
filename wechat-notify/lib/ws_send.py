"""Send one WeChat text from the box over WebSocket (type 1000 then 3001).

Returns a redacted status dict. Never logs or returns to_wxid / message body.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import ssl
import struct
import time
from typing import Any

from .gateway import gateway_public, load_gateway
from .secrets import assert_no_secret_leak, load_to_wxid, redact_obj

CONNECT_TIMEOUT = 8
IO_TIMEOUT = 20
INIT_WAIT = 12
SEND_WAIT = 15


def _sanitize_text(text: str) -> str:
    msg = str(text or "")
    try:
        wid = load_to_wxid()
        if wid and wid in msg:
            msg = msg.replace(wid, "***")
    except Exception:
        pass
    return msg[:400]


def _recv_until(sock: socket.socket, sep: bytes = b"\r\n\r\n", limit: int = 65536) -> bytes:
    data = b""
    while sep not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise RuntimeError("websocket handshake closed")
        data += chunk
        if len(data) > limit:
            raise RuntimeError("handshake too large")
    return data


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise RuntimeError("connection closed")
        data += chunk
    return data


def _mask_frame(payload: bytes, opcode: int = 1) -> bytes:
    mask = os.urandom(4)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    n = len(payload)
    if n < 126:
        header = struct.pack("!BB", 0x80 | opcode, 0x80 | n)
    elif n < 65536:
        header = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, n)
    else:
        header = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, n)
    return header + mask + masked


def _ws_recv_message(sock: socket.socket, leftover: list[bytes]):
    def _pull(n: int) -> bytes:
        buf = leftover[0]
        while len(buf) < n:
            chunk = sock.recv(max(n - len(buf), 4096))
            if not chunk:
                raise RuntimeError("connection closed")
            buf += chunk
        out, rest = buf[:n], buf[n:]
        leftover[0] = rest
        return out

    data = b""
    opcode0 = None
    while True:
        hdr = _pull(2)
        b1, b2 = hdr
        fin = b1 & 0x80
        opcode = b1 & 0x0F
        masked = b2 & 0x80
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack("!H", _pull(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", _pull(8))[0]
        mask = _pull(4) if masked else b""
        payload = _pull(n)
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        if opcode == 0x8:
            return None
        if opcode == 0x9:
            sock.sendall(_mask_frame(payload, 0xA))
            continue
        if opcode == 0xA:
            continue
        if opcode in (0x1, 0x2) or (opcode == 0x0 and opcode0 is not None):
            if opcode in (0x1, 0x2):
                opcode0 = opcode
                data = payload
            else:
                data += payload
            if fin:
                return data.decode("utf-8", "replace") if opcode0 == 0x1 else data


def _req(sock: socket.socket, leftover: list[bytes], payload: dict[str, Any], wait_s: float):
    sock.sendall(_mask_frame(json.dumps(payload, ensure_ascii=False).encode("utf-8"), 1))
    deadline = time.time() + wait_s
    while time.time() < deadline:
        sock.settimeout(max(1.0, deadline - time.time()))
        raw = _ws_recv_message(sock, leftover)
        if raw is None:
            raise RuntimeError("websocket closed")
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw
    raise TimeoutError(f"no reply for type={payload.get('type')}")


def redact_ws_resp(resp: Any) -> dict[str, Any]:
    if not isinstance(resp, dict):
        return {"type": type(resp).__name__, "preview": _sanitize_text(str(resp)[:160])}
    keep: dict[str, Any] = {}
    for k, v in resp.items():
        lk = str(k).lower()
        if lk in {
            "type", "code", "status", "msg", "message", "error", "err_msg",
            "error_code", "err_code", "ret", "success", "ok", "result",
            "msgid", "msg_id", "id",
        }:
            if not isinstance(v, (dict, list)):
                if isinstance(v, str):
                    keep[k] = _sanitize_text(v)
                else:
                    keep[k] = v
            else:
                keep[k] = type(v).__name__
    keep["_keys"] = sorted(map(str, resp.keys()))
    return keep


def send_ok(resp: Any) -> bool:
    if not isinstance(resp, dict):
        return False
    if resp.get("ok") is True or resp.get("success") is True:
        return True
    for k in ("code", "status", "error_code", "err_code", "ret"):
        if k in resp and resp[k] in (0, "0", 200, "200", "ok", "OK", "success"):
            return True
    if "error" in resp and resp["error"]:
        return False
    if resp.get("type") in (3001, "3001") and not resp.get("error") and not resp.get("err_msg"):
        return True
    return False


def _ws_connect(host: str, port: int, path: str, *, tls: bool, timeout: float) -> tuple[socket.socket, list[bytes], str]:
    key = base64.b64encode(os.urandom(16)).decode()
    sock: socket.socket = socket.create_connection((host, port), timeout=timeout)
    if tls:
        ctx = ssl.create_default_context()
        sock = ctx.wrap_socket(sock, server_hostname=host)
    sock.settimeout(IO_TIMEOUT)
    host_hdr = f"{host}:{port}" if port not in (80, 443) else host
    sock.sendall((
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host_hdr}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        "\r\n"
    ).encode())
    raw = _recv_until(sock)
    head, rest = raw.split(b"\r\n\r\n", 1)
    first = head.split(b"\r\n", 1)[0].decode("iso-8859-1", "replace")
    if " 101 " not in first:
        raise RuntimeError("websocket handshake failed: " + first)
    return sock, [rest], first


def send_text(content: str, *, gateway: dict[str, Any] | None = None) -> dict[str, Any]:
    """Send `content` to the configured Colen target. Redacted result only."""
    gw = gateway_public(gateway or load_gateway())
    out: dict[str, Any] = {
        "ok": False,
        "via": "direct_ws",
        "host": gw["host"],
        "port": gw["port"],
        "path": gw["path"],
        "tls": gw["tls"],
        "url": gw["url"],
        "content_len": len(content or ""),
    }
    sock = None
    try:
        if not content or not str(content).strip():
            raise RuntimeError("empty_content")
        assert_no_secret_leak(content)
        to = load_to_wxid()
        sock, leftover, handshake = _ws_connect(
            gw["host"], int(gw["port"]), gw["path"], tls=bool(gw["tls"]), timeout=CONNECT_TIMEOUT,
        )
        out["handshake"] = "101 Switching Protocols" if "101" in handshake else _sanitize_text(handshake)
        init = _req(sock, leftover, {"type": 1000}, INIT_WAIT)
        out["init"] = redact_ws_resp(init)
        out["init_ok"] = bool(isinstance(init, dict) and (init.get("success") is True or init.get("ok") is True))
        send_resp = _req(sock, leftover, {"type": 3001, "to_wxid": to, "content": content}, SEND_WAIT)
        out["send"] = redact_ws_resp(send_resp)
        out["ok"] = send_ok(send_resp)
        if not out["ok"]:
            out["error"] = "send_not_ok"
    except Exception as e:
        out["ok"] = False
        out["error"] = _sanitize_text(f"{type(e).__name__}: {e}")
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
    return redact_obj(out)
