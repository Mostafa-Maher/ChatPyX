"""
client_core.py — Client-side session logic.

Responsibilities:
    • Connect to server, authenticate
    • Maintain Connection object with heartbeat
    • Dispatch incoming frames to registered handlers
    • High-level API: send_message, send_file, start_call, etc.
    • Audio/video capture threads (optional, when hardware available)
"""

import io
import logging
import os
import platform
import socket
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Optional

from networking import Connection, send_frame, recv_frame
from utils.helpers import (
    file_chunks, file_mime, is_image, gen_transfer_id,
    bytes_to_b64, b64_to_bytes, resize_image_bytes,
    cv_frame_to_jpeg, pyaudio_available, get_pyaudio,
    AUDIO_RATE, AUDIO_CHANNELS, AUDIO_CHUNK, AUDIO_FORMAT,
)

log = logging.getLogger("client")

# ─────────────────────────────────────────────────────────────────────────────

class IncomingTransfer:
    """Buffer for a file being received in chunks."""
    def __init__(self, meta: dict):
        self.transfer_id = meta["transfer_id"]
        self.filename    = meta["filename"]
        self.total_size  = meta.get("total_size", 0)
        self.total_chunks= meta.get("total_chunks", 1)
        self.mime        = meta.get("mime", "application/octet-stream")
        self.sender      = meta.get("sender", "")
        self.chunks: Dict[int, bytes] = {}
        self.received    = 0
        self.started_at  = time.time()

    def add_chunk(self, index: int, data: bytes):
        self.chunks[index] = data
        self.received += len(data)

    def complete(self) -> bool:
        return len(self.chunks) >= self.total_chunks

    def assemble(self) -> bytes:
        return b"".join(self.chunks[i] for i in sorted(self.chunks))


class CallState:
    """Tracks the current voice/video call."""
    IDLE    = "idle"
    RINGING = "ringing"   # we sent request, waiting
    INCOMING= "incoming"  # they called us
    ACTIVE  = "active"

    def __init__(self):
        self.status   = self.IDLE
        self.peer     = None
        self.call_type= None   # "audio" | "video"


# ─────────────────────────────────────────────────────────────────────────────

class ChatClient:
    """
    All client-side logic, no UI dependencies.
    The UI registers callbacks to be notified of events.
    """

    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port
        self.username: Optional[str] = None
        self._conn: Optional[Connection] = None

        # Callbacks — UI sets these before connecting
        self.on_message:       Optional[Callable] = None   # (sender, text, ts)
        self.on_user_list:     Optional[Callable] = None   # (list[str],)
        self.on_file_start:    Optional[Callable] = None   # (IncomingTransfer,)
        self.on_file_progress: Optional[Callable] = None   # (transfer_id, pct)
        self.on_file_done:     Optional[Callable] = None   # (IncomingTransfer, bytes)
        self.on_voice_note:    Optional[Callable] = None   # (sender, wav_bytes)
        self.on_call_request:  Optional[Callable] = None   # (sender, call_type)
        self.on_call_accepted: Optional[Callable] = None   # ()
        self.on_call_rejected: Optional[Callable] = None   # ()
        self.on_call_ended:    Optional[Callable] = None   # ()
        self.on_audio_chunk:   Optional[Callable] = None   # (raw_bytes)
        self.on_video_chunk:   Optional[Callable] = None   # (jpeg_bytes)
        self.on_disconnect:    Optional[Callable] = None   # ()

        # File receive buffers
        self._transfers: Dict[str, IncomingTransfer] = {}

        # Call state
        self.call = CallState()

        # Streaming threads
        self._audio_capture_thread: Optional[threading.Thread] = None
        self._video_capture_thread: Optional[threading.Thread] = None
        self._audio_play_thread:    Optional[threading.Thread] = None
        self._stop_capture = threading.Event()
        self._audio_queue: list = []
        self._audio_lock   = threading.Lock()

    # ── connection ───────────────────────────────────────────────────────────

    def connect(self, username: str, password: str, action: str = "login") -> tuple:
        """
        Connect and authenticate.  Returns (True, "") or (False, error_msg).
        Blocks until auth response received.
        """
        try:
            sock = socket.create_connection((self.host, self.port), timeout=10)
            sock.settimeout(10)
            send_frame(sock, {"type": action, "username": username, "password": password})
            response = recv_frame(sock)
            if not response or not response.get("ok"):
                sock.close()
                return False, response.get("error", "Connection failed") if response else "No response from server"

            sock.settimeout(None)
            self.username = username
            self._conn = Connection(
                sock,
                on_message   = self._dispatch,
                on_disconnect= self._handle_disconnect,
                label        = username,
            )
            log.info("Connected as %s", username)
            return True, ""
        except ConnectionRefusedError:
            return False, "Could not connect — is the server running?"
        except socket.timeout:
            return False, "Connection timed out."
        except Exception as e:
            return False, str(e)

    def disconnect(self):
        if self._conn:
            self._conn.close()

    # ── messaging ────────────────────────────────────────────────────────────

    def send_message(self, receiver: str, text: str):
        if not self._conn:
            log.warning("send_message called but not connected")
            return
        log.info("Sending message to %s: %s", receiver, text[:50])
        self._conn.send({
            "type":     "message",
            "sender":   self.username,
            "receiver": receiver,
            "text":     text,
            "ts":       time.time(),
        })

    # ── file transfer ────────────────────────────────────────────────────────

    def send_file(self, receiver: str, path: str,
                  progress_cb: Optional[Callable[[int], None]] = None):
        """Send file in chunks on a background thread."""
        threading.Thread(
            target=self._send_file_thread,
            args=(receiver, path, progress_cb),
            daemon=True,
        ).start()

    def _send_file_thread(self, receiver: str, path: str, progress_cb):
        tid   = gen_transfer_id()
        fname = os.path.basename(path)
        fsize = os.path.getsize(path)
        mime  = file_mime(path)

        # Meta frame
        self._conn.send({
            "type":         "file_meta",
            "sender":       self.username,
            "receiver":     receiver,
            "transfer_id":  tid,
            "filename":     fname,
            "total_size":   fsize,
            "mime":         mime,
        })

        for chunk, idx, total in file_chunks(path):
            self._conn.send_binary({
                "type":        "file_chunk",
                "sender":      self.username,
                "receiver":    receiver,
                "transfer_id": tid,
                "chunk_index": idx,
                "total_chunks":total,
            }, chunk)
            if progress_cb:
                progress_cb(int((idx + 1) / total * 100))
            time.sleep(0.002)  # small throttle to avoid flooding

        self._conn.send({
            "type":        "file_end",
            "sender":      self.username,
            "receiver":    receiver,
            "transfer_id": tid,
        })

    # ── voice note ───────────────────────────────────────────────────────────

    def send_voice_note(self, receiver: str, wav_bytes: bytes):
        """Send recorded WAV bytes as base64 payload."""
        self._conn.send({
            "type":     "voice_note",
            "sender":   self.username,
            "receiver": receiver,
            "data":     bytes_to_b64(wav_bytes),
            "ts":       time.time(),
        })

    # ── call control ─────────────────────────────────────────────────────────

    def start_call(self, receiver: str, call_type: str = "audio"):
        self.call.status    = CallState.RINGING
        self.call.peer      = receiver
        self.call.call_type = call_type
        log.info("Starting %s call with %s", call_type, receiver)
        self._conn.send({
            "type":      "call_request",
            "sender":    self.username,
            "receiver":  receiver,
            "call_type": call_type,
        })

    def accept_call(self):
        peer = self.call.peer
        self.call.status = CallState.ACTIVE
        log.info("Accepting call from %s (type=%s)", peer, self.call.call_type)
        self._conn.send({
            "type":     "call_accept",
            "sender":   self.username,
            "receiver": peer,
        })
        self._start_streaming()

    def reject_call(self):
        peer = self.call.peer
        self.call.status = CallState.IDLE
        log.info("Rejecting call from %s", peer)
        self._conn.send({
            "type":     "call_reject",
            "sender":   self.username,
            "receiver": peer,
        })
        self.call.peer = None

    def end_call(self):
        peer = self.call.peer
        if peer:
            log.info("Ending call with %s", peer)
            self._conn.send({
                "type":     "call_end",
                "sender":   self.username,
                "receiver": peer,
            })
        self._stop_streaming()
        self.call.status = CallState.IDLE
        self.call.peer   = None

    # ── streaming ────────────────────────────────────────────────────────────

    def _start_streaming(self):
        log.info("Starting media streams (call_type=%s)", self.call.call_type)
        self._stop_capture.clear()

        if pyaudio_available():
            self._audio_capture_thread = threading.Thread(
                target=self._audio_capture_loop, daemon=True,
                name="audio-cap"
            )
            self._audio_capture_thread.start()

            self._audio_play_thread = threading.Thread(
                target=self._audio_play_loop, daemon=True,
                name="audio-play"
            )
            self._audio_play_thread.start()
        else:
            log.warning("PyAudio not available — voice call degraded")

        if self.call.call_type == "video":
            self._video_capture_thread = threading.Thread(
                target=self._video_capture_loop, daemon=True,
                name="video-cap"
            )
            self._video_capture_thread.start()

    def _stop_streaming(self):
        log.info("Stopping media streams")
        self._stop_capture.set()

    def _audio_capture_loop(self):
        import pyaudio
        pa   = get_pyaudio()
        fmt  = pyaudio.paInt16
        try:
            stream = pa.open(
                format=fmt, channels=AUDIO_CHANNELS,
                rate=AUDIO_RATE, input=True,
                frames_per_buffer=AUDIO_CHUNK,
            )
        except Exception as e:
            log.warning("Audio input error: %s", e)
            return
        log.info("Audio capture started")
        while not self._stop_capture.is_set() and self.call.status == CallState.ACTIVE:
            try:
                data = stream.read(AUDIO_CHUNK, exception_on_overflow=False)
                if self._conn and self.call.peer:
                    self._conn.send_binary({
                        "type":     "audio_chunk",
                        "sender":   self.username,
                        "receiver": self.call.peer,
                    }, data)
            except Exception:
                break
        stream.stop_stream()
        stream.close()
        log.info("Audio capture stopped")

    def _audio_play_loop(self):
        import pyaudio
        pa  = get_pyaudio()
        fmt = pyaudio.paInt16
        try:
            stream = pa.open(
                format=fmt, channels=AUDIO_CHANNELS,
                rate=AUDIO_RATE, output=True,
                frames_per_buffer=AUDIO_CHUNK,
            )
        except Exception as e:
            log.warning("Audio output error: %s", e)
            return
        log.info("Audio playback started")
        while not self._stop_capture.is_set() and self.call.status == CallState.ACTIVE:
            with self._audio_lock:
                chunk = self._audio_queue.pop(0) if self._audio_queue else None
            if chunk:
                try:
                    stream.write(chunk)
                except Exception:
                    break
            else:
                time.sleep(0.01)
        stream.stop_stream()
        stream.close()
        log.info("Audio playback stopped")

    def _video_capture_loop(self):
        """
        Capture webcam frames and send them as JPEG-compressed binary frames.
        Uses DirectShow backend on Windows for reliable camera access.
        """
        try:
            import cv2
        except ImportError:
            log.warning("OpenCV not available — no video capture")
            return

        # ─── FIX: Use platform-specific camera backend ───
        # On Windows, cv2.CAP_DSHOW (DirectShow) is required for many webcams.
        # Without it, VideoCapture(0) often fails silently.
        if platform.system() == "Windows":
            log.info("Opening camera with DirectShow backend (Windows)")
            cap = cv2.VideoCapture(0, cv2.CAP_DSHOW)
        else:
            cap = cv2.VideoCapture(0)

        # Retry camera open with fallback
        if not cap.isOpened():
            log.warning("First camera open attempt failed, retrying with default backend...")
            cap = cv2.VideoCapture(0)

        if not cap.isOpened():
            log.error("Could not open webcam after retries")
            return

        cap.set(cv2.CAP_PROP_FRAME_WIDTH,  320)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 240)
        cap.set(cv2.CAP_PROP_FPS, 15)
        log.info("Video capture started (resolution: %.0fx%.0f)",
                 cap.get(cv2.CAP_PROP_FRAME_WIDTH),
                 cap.get(cv2.CAP_PROP_FRAME_HEIGHT))

        consecutive_failures = 0
        while not self._stop_capture.is_set() and self.call.status == CallState.ACTIVE:
            ret, frame = cap.read()
            if not ret:
                consecutive_failures += 1
                if consecutive_failures > 30:
                    log.error("Too many consecutive frame read failures, stopping capture")
                    break
                time.sleep(0.05)
                continue
            consecutive_failures = 0

            jpeg = cv_frame_to_jpeg(frame, quality=40)
            if jpeg and self._conn and self.call.peer:
                self._conn.send_binary({
                    "type":     "video_chunk",
                    "sender":   self.username,
                    "receiver": self.call.peer,
                }, jpeg)
            time.sleep(1 / 15)  # ~15 FPS

        cap.release()
        log.info("Video capture stopped")

    # ── dispatch incoming frames ─────────────────────────────────────────────

    def _dispatch(self, frame: dict):
        t = frame.get("type", "")
        log.debug("Dispatch: type=%s sender=%s", t, frame.get("sender", "?"))

        if t == "message":
            if self.on_message:
                self.on_message(frame["sender"], frame.get("text", ""),
                                frame.get("ts", time.time()))

        elif t == "user_list":
            log.info("Received user_list: %s", frame.get("users", []))
            if self.on_user_list:
                users = [u for u in frame.get("users", []) if u != self.username]
                self.on_user_list(users)

        elif t == "file_meta":
            tr = IncomingTransfer(frame)
            self._transfers[tr.transfer_id] = tr
            if self.on_file_start:
                self.on_file_start(tr)

        elif t == "file_chunk":
            tid = frame.get("transfer_id")
            raw = frame.get("_raw", b"")
            tr  = self._transfers.get(tid)
            if tr and raw:
                tr.add_chunk(frame["chunk_index"], raw)
                if self.on_file_progress and tr.total_size:
                    pct = int(tr.received / tr.total_size * 100)
                    self.on_file_progress(tid, pct)

        elif t == "file_end":
            tid = frame.get("transfer_id")
            tr  = self._transfers.pop(tid, None)
            if tr and self.on_file_done:
                self.on_file_done(tr, tr.assemble())

        elif t == "voice_note":
            data = b64_to_bytes(frame.get("data", ""))
            if self.on_voice_note:
                self.on_voice_note(frame["sender"], data)

        elif t == "call_request":
            log.info("Incoming call from %s (type=%s)",
                     frame["sender"], frame.get("call_type", "audio"))
            self.call.status    = CallState.INCOMING
            self.call.peer      = frame["sender"]
            self.call.call_type = frame.get("call_type", "audio")
            if self.on_call_request:
                self.on_call_request(frame["sender"], frame.get("call_type", "audio"))

        elif t == "call_accept":
            log.info("Call accepted by %s", frame.get("sender", "?"))
            self.call.status = CallState.ACTIVE
            self._start_streaming()
            if self.on_call_accepted:
                self.on_call_accepted()

        elif t == "call_reject":
            log.info("Call rejected by %s", frame.get("sender", "?"))
            self.call.status = CallState.IDLE
            self.call.peer   = None
            if self.on_call_rejected:
                self.on_call_rejected()

        elif t == "call_end":
            log.info("Call ended by %s", frame.get("sender", "?"))
            self._stop_streaming()
            self.call.status = CallState.IDLE
            self.call.peer   = None
            if self.on_call_ended:
                self.on_call_ended()

        elif t == "audio_chunk":
            raw = frame.get("_raw", b"")
            if raw:
                with self._audio_lock:
                    self._audio_queue.append(raw)
                if self.on_audio_chunk:
                    self.on_audio_chunk(raw)

        elif t == "video_chunk":
            raw = frame.get("_raw", b"")
            if raw and self.on_video_chunk:
                self.on_video_chunk(raw)

        else:
            log.debug("Unhandled frame type: %s", t)

    def _handle_disconnect(self):
        log.info("Disconnected from server")
        self._stop_streaming()
        if self.on_disconnect:
            self.on_disconnect()
