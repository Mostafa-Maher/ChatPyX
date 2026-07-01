"""
utils/helpers.py — Shared utility functions for the chat client.
"""

import base64
import hashlib
import io
import mimetypes
import os
import time
import uuid
from pathlib import Path
from typing import Iterator, Tuple, Optional

# ── file helpers ────────────────────────────────────────────────────────────

CHUNK_SIZE = 32_768  # 32 KB per chunk


def file_chunks(path: str) -> Iterator[Tuple[bytes, int, int]]:
    """
    Yield (chunk_bytes, chunk_index, total_chunks) from a file.
    Uses CHUNK_SIZE for each chunk.
    """
    size = os.path.getsize(path)
    total = max(1, (size + CHUNK_SIZE - 1) // CHUNK_SIZE)
    with open(path, "rb") as f:
        idx = 0
        while True:
            data = f.read(CHUNK_SIZE)
            if not data:
                break
            yield data, idx, total
            idx += 1


def file_mime(path: str) -> str:
    mime, _ = mimetypes.guess_type(path)
    return mime or "application/octet-stream"


def is_image(path: str) -> bool:
    mime = file_mime(path)
    return mime.startswith("image/")


def bytes_to_b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def b64_to_bytes(s: str) -> bytes:
    return base64.b64decode(s)


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def gen_transfer_id() -> str:
    return uuid.uuid4().hex[:12]


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ── image helpers (Pillow) ───────────────────────────────────────────────────

def resize_image_bytes(data: bytes, max_w: int = 320, max_h: int = 240) -> bytes:
    """Resize raw image bytes to fit within max_w×max_h, return PNG bytes."""
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(data))
        img.thumbnail((max_w, max_h), Image.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="PNG")
        return out.getvalue()
    except Exception:
        return data


def pil_image_from_bytes(data: bytes):
    """Return PIL Image from bytes, or None on error."""
    try:
        from PIL import Image
        return Image.open(io.BytesIO(data))
    except Exception:
        return None


def cv_frame_to_jpeg(frame, quality: int = 50) -> Optional[bytes]:
    """Convert an OpenCV BGR frame to JPEG bytes."""
    try:
        import cv2
        _, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
        return bytes(buf)
    except Exception:
        return None


def jpeg_to_pil(data: bytes):
    """Convert JPEG bytes to PIL Image."""
    return pil_image_from_bytes(data)


# ── audio helpers (pyaudio optional) ────────────────────────────────────────

AUDIO_RATE = 16000
AUDIO_CHANNELS = 1
AUDIO_CHUNK = 1024
AUDIO_FORMAT = None   # set at runtime when pyaudio is available

_audio_available: Optional[bool] = None
_pa_instance = None


def pyaudio_available() -> bool:
    global _audio_available, AUDIO_FORMAT
    if _audio_available is None:
        try:
            import pyaudio
            AUDIO_FORMAT = pyaudio.paInt16
            _audio_available = True
        except ImportError:
            _audio_available = False
    return _audio_available


def get_pyaudio():
    """Return (possibly cached) PyAudio instance, or None."""
    global _pa_instance
    if not pyaudio_available():
        return None
    if _pa_instance is None:
        import pyaudio
        _pa_instance = pyaudio.PyAudio()
    return _pa_instance


# ── emoji data (tiny built-in set) ──────────────────────────────────────────

EMOJI_GROUPS = {
    "😊 Faces": [
        "😀","😁","😂","🤣","😊","😇","🙂","😉","😍","🥰",
        "😘","😎","🤩","🥳","😏","😒","😞","😔","😟","😕",
        "😣","😖","😫","😩","🥺","😢","😭","😤","😠","😡",
    ],
    "👋 Gestures": [
        "👍","👎","👊","✊","🤛","🤜","🤞","✌️","🤟","🤘",
        "👌","🤏","👈","👉","👆","👇","☝️","👋","🤚","🖐️",
    ],
    "❤️ Hearts": [
        "❤️","🧡","💛","💚","💙","💜","🖤","🤍","🤎","💔",
        "❣️","💕","💞","💓","💗","💖","💘","💝","💟","☮️",
    ],
    "🎉 Misc": [
        "🎉","🎊","🎈","🎁","🏆","🥇","⭐","🌟","✨","💫",
        "🔥","💥","🌈","☀️","⚡","❄️","🌊","🍕","🍔","☕",
    ],
}


# ── timestamp formatting ─────────────────────────────────────────────────────

def fmt_time(ts: float) -> str:
    """Format a Unix timestamp as HH:MM."""
    return time.strftime("%H:%M", time.localtime(ts))


def fmt_date(ts: float) -> str:
    """Format a Unix timestamp as friendly date string."""
    now = time.time()
    diff = now - ts
    if diff < 86400:
        return "Today"
    if diff < 172800:
        return "Yesterday"
    return time.strftime("%d %b %Y", time.localtime(ts))
