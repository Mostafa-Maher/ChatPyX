"""
networking.py — Structured protocol, framing, and connection utilities.

All messages use a length-prefixed, type-tagged binary protocol so that TCP
stream boundaries never cause partial-read bugs.

Frame format (text):
    [1-byte type=0x01][4-byte big-endian JSON length][UTF-8 JSON]

Frame format (binary — for audio/video/file chunks):
    [1-byte type=0x02][4-byte big-endian JSON header length][UTF-8 JSON header]
                      [4-byte big-endian raw payload length][raw bytes]

The type byte eliminates the old fragile heuristic (trailing '\\n') that
could misidentify regular JSON as binary frames.
"""

import json
import socket
import struct
import threading
import time
import logging
from typing import Callable, Optional

log = logging.getLogger("networking")

HEADER_SIZE = 4          # bytes for length prefix
HEARTBEAT_INTERVAL = 15  # seconds between pings
HEARTBEAT_TIMEOUT = 45   # seconds before declaring dead

# Frame type markers (single byte)
FRAME_TEXT   = b'\x01'
FRAME_BINARY = b'\x02'


# ─────────────────────────── low-level framing ────────────────────────────

def send_frame(sock: socket.socket, payload: dict) -> None:
    """Encode dict as JSON and send as a type-tagged, length-prefixed frame."""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    header = struct.pack(">I", len(data))
    sock.sendall(FRAME_TEXT + header + data)


def send_binary_frame(sock: socket.socket, meta: dict, raw: bytes) -> None:
    """
    Send a JSON metadata header followed by a raw binary payload.
    Both parts are length-prefixed so the receiver knows exactly how many
    bytes to read for each.
    """
    meta["chunk_size"] = len(raw)
    header_bytes = json.dumps(meta, ensure_ascii=False).encode("utf-8")
    # Type byte + header length + header + raw length + raw payload
    packet = (
        FRAME_BINARY
        + struct.pack(">I", len(header_bytes))
        + header_bytes
        + struct.pack(">I", len(raw))
        + raw
    )
    sock.sendall(packet)


def recv_frame(sock: socket.socket) -> Optional[dict]:
    """
    Blocking read of one frame.  Returns parsed dict or None on EOF/error.
    Binary frames have their raw payload stored under the '_raw' key.
    """
    # 1) Read the 1-byte frame type
    type_byte = _recv_exactly(sock, 1)
    if type_byte is None:
        return None

    # 2) Read the 4-byte JSON header/body length
    raw_len = _recv_exactly(sock, HEADER_SIZE)
    if raw_len is None:
        return None
    (length,) = struct.unpack(">I", raw_len)
    if length == 0:
        return {}

    # 3) Read the JSON payload
    raw_data = _recv_exactly(sock, length)
    if raw_data is None:
        return None
    frame = json.loads(raw_data.decode("utf-8"))

    # 4) If binary frame, read the raw payload that follows
    if type_byte == FRAME_BINARY:
        raw_size_bytes = _recv_exactly(sock, 4)
        if raw_size_bytes is None:
            return None
        (raw_size,) = struct.unpack(">I", raw_size_bytes)
        if raw_size > 0:
            raw_payload = _recv_exactly(sock, raw_size)
            if raw_payload is None:
                return None
            frame["_raw"] = raw_payload
        else:
            frame["_raw"] = b""

    return frame


def _recv_exactly(sock: socket.socket, n: int) -> Optional[bytes]:
    """Read exactly n bytes from sock; return None on EOF or error."""
    buf = bytearray()
    while len(buf) < n:
        try:
            chunk = sock.recv(n - len(buf))
        except (OSError, ConnectionResetError, ConnectionAbortedError):
            return None
        if not chunk:
            return None
        buf += chunk
    return bytes(buf)


# ──────────────────────── Connection abstraction ──────────────────────────

class Connection:
    """
    Thread-safe wrapper around a TCP socket.

    • Runs a dedicated recv-loop thread that calls on_message(frame_dict).
    • Sends heartbeat pings; disconnects if pong not received in time.
    • Exposes send() / send_binary() / close().
    """

    def __init__(
        self,
        sock: socket.socket,
        on_message: Callable[[dict], None],
        on_disconnect: Callable[[], None],
        label: str = "conn",
    ):
        self.sock = sock
        self.on_message = on_message
        self.on_disconnect = on_disconnect
        self.label = label
        self._send_lock = threading.Lock()       # protects socket writes
        self._disconnect_lock = threading.Lock() # makes _disconnect idempotent
        self._alive = True
        self._last_pong = time.monotonic()

        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(None)  # blocking

        self._recv_thread = threading.Thread(
            target=self._recv_loop, daemon=True, name=f"recv-{label}"
        )
        self._recv_thread.start()

        self._hb_thread = threading.Thread(
            target=self._heartbeat_loop, daemon=True, name=f"hb-{label}"
        )
        self._hb_thread.start()

    # ── public API ──────────────────────────────────────────────────────

    def send(self, payload: dict) -> bool:
        """Send a JSON text frame. Returns False on failure."""
        if not self._alive:
            return False
        try:
            with self._send_lock:
                send_frame(self.sock, payload)
            return True
        except OSError as e:
            log.warning("[%s] send error: %s", self.label, e)
            self._disconnect()
            return False

    def send_binary(self, meta: dict, raw: bytes) -> bool:
        """Send a binary frame (JSON header + raw bytes). Returns False on failure."""
        if not self._alive:
            return False
        try:
            with self._send_lock:
                send_binary_frame(self.sock, meta, raw)
            return True
        except OSError as e:
            log.warning("[%s] send_binary error: %s", self.label, e)
            self._disconnect()
            return False

    def close(self):
        """Cleanly shut down this connection."""
        self._disconnect()

    @property
    def alive(self) -> bool:
        return self._alive

    # ── internal ────────────────────────────────────────────────────────

    def _recv_loop(self):
        log.debug("[%s] recv-loop started", self.label)
        while self._alive:
            try:
                frame = recv_frame(self.sock)
            except Exception as e:
                log.debug("[%s] recv exception: %s", self.label, e)
                break
            if frame is None:
                break
            if frame.get("type") == "ping":
                self.send({"type": "pong"})
                continue
            if frame.get("type") == "pong":
                self._last_pong = time.monotonic()
                continue
            try:
                self.on_message(frame)
            except Exception as e:
                log.exception("[%s] on_message error: %s", self.label, e)
        self._disconnect()

    def _heartbeat_loop(self):
        while self._alive:
            time.sleep(HEARTBEAT_INTERVAL)
            if not self._alive:
                break
            self.send({"type": "ping"})
            if time.monotonic() - self._last_pong > HEARTBEAT_TIMEOUT:
                log.warning("[%s] heartbeat timeout — disconnecting", self.label)
                self._disconnect()
                break

    def _disconnect(self):
        """Idempotent, thread-safe disconnect."""
        with self._disconnect_lock:
            if not self._alive:
                return
            self._alive = False
        log.debug("[%s] disconnecting", self.label)
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
        try:
            self.on_disconnect()
        except Exception:
            pass
