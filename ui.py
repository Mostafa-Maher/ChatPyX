"""
ui.py — Complete Modern Chat UI (Discord/WhatsApp Desktop style)

Layout:
    ┌──────────────────────────────────────────────────────────┐
    │  LOGIN SCREEN (shown first)                              │
    │    centered card with username/password + login/register │
    └──────────────────────────────────────────────────────────┘

    ┌──────────────────────────────────────────────────────────┐
    │ MAIN APP                                                 │
    │ ┌────────┬─────────────────────────────┐                │
    │ │SIDEBAR │  TOP BAR (peer + call btns)  │                │
    │ │        ├─────────────────────────────┤                │
    │ │ users  │  MESSAGE AREA (scrollable)   │                │
    │ │        ├─────────────────────────────┤                │
    │ │        │  INPUT BAR                   │                │
    │ └────────┴─────────────────────────────┘                │
    └──────────────────────────────────────────────────────────┘

Design: dark mode, flat modern, message bubbles via Canvas.
"""

import io
import logging
import os
import queue
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog, font, messagebox, scrolledtext, ttk
from typing import Optional

# PIL is required; OpenCV is optional
try:
    from PIL import Image, ImageTk, ImageDraw, ImageFont
    PIL_OK = True
except ImportError:
    PIL_OK = False

from client_core import ChatClient, CallState, IncomingTransfer
from utils.helpers import (
    bytes_to_b64, b64_to_bytes, resize_image_bytes,
    EMOJI_GROUPS, fmt_time, pyaudio_available, human_size,
)

log = logging.getLogger("ui")

# ─────────────────────────── Design tokens ───────────────────────────────────

C = {
    "bg":          "#0f1117",   # main background
    "sidebar":     "#16181f",   # sidebar
    "panel":       "#1c1e26",   # chat panels
    "input_bg":    "#252731",   # input box
    "bubble_sent": "#5865f2",   # sent message
    "bubble_recv": "#2a2d3a",   # received message
    "accent":      "#5865f2",   # primary accent (blurple)
    "accent2":     "#eb459e",   # secondary accent (pink)
    "green":       "#57f287",   # online/success
    "red":         "#ed4245",   # danger/error
    "yellow":      "#fee75c",   # warning
    "text":        "#e8eaf0",   # primary text
    "text_dim":    "#72767d",   # secondary/dimmed text
    "text_muted":  "#4f5460",   # very muted
    "divider":     "#2a2d3a",   # separators
    "hover":       "#2d3042",   # hover state
    "selected":    "#383c50",   # selected list item
    "top_bar":     "#16181f",   # top bar background
}

FONT_FAMILY  = "Helvetica"   # falls back nicely everywhere
FONT_MONO    = "Courier"
MSG_FONT     = (FONT_FAMILY, 11)
MSG_FONT_B   = (FONT_FAMILY, 11, "bold")
LABEL_FONT   = (FONT_FAMILY, 10)
SMALL_FONT   = (FONT_FAMILY, 9)
TITLE_FONT   = (FONT_FAMILY, 14, "bold")
HEADER_FONT  = (FONT_FAMILY, 18, "bold")


# ─────────────────────────── Helper widgets ──────────────────────────────────

def _flat_btn(parent, text, command, bg=None, fg=None,
              pad_x=14, pad_y=6, font_=None, cursor="hand2", **kw):
    bg  = bg or C["accent"]
    fg  = fg or C["text"]
    f   = font_ or (FONT_FAMILY, 10, "bold")
    btn = tk.Label(parent, text=text, bg=bg, fg=fg,
                   font=f, cursor=cursor,
                   padx=pad_x, pady=pad_y, **kw)
    btn.bind("<Button-1>", lambda e: command())
    def _enter(e): btn.config(bg=_lighten(bg, 20))
    def _leave(e): btn.config(bg=bg)
    btn.bind("<Enter>", _enter)
    btn.bind("<Leave>", _leave)
    return btn


def _icon_btn(parent, text, command, bg=None, size=22):
    bg = bg or C["panel"]
    btn = tk.Label(parent, text=text, bg=bg, fg=C["text"],
                   font=(FONT_FAMILY, size), cursor="hand2")
    btn.bind("<Button-1>", lambda e: command())
    btn.bind("<Enter>", lambda e: btn.config(fg=C["accent"]))
    btn.bind("<Leave>", lambda e: btn.config(fg=C["text"]))
    return btn


def _entry(parent, show=None, **kw):
    e = tk.Entry(parent, bg=C["input_bg"], fg=C["text"],
                 insertbackground=C["text"],
                 relief="flat", font=MSG_FONT,
                 highlightthickness=1,
                 highlightcolor=C["accent"],
                 highlightbackground=C["divider"],
                 show=show or "", **kw)
    return e


def _lighten(hex_color: str, amount: int = 20) -> str:
    """Lighten a hex color by a fixed RGB amount."""
    try:
        h = hex_color.lstrip("#")
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
        r = min(255, r + amount)
        g = min(255, g + amount)
        b = min(255, b + amount)
        return f"#{r:02x}{g:02x}{b:02x}"
    except Exception:
        return hex_color


# ─────────────────────────── Login Screen ────────────────────────────────────

class LoginScreen(tk.Frame):
    def __init__(self, master, on_connect):
        super().__init__(master, bg=C["bg"])
        self.on_connect = on_connect
        self._build()

    def _build(self):
        self.pack(fill="both", expand=True)
        # Centered card
        outer = tk.Frame(self, bg=C["bg"])
        outer.place(relx=0.5, rely=0.5, anchor="center")

        card = tk.Frame(outer, bg=C["panel"], padx=40, pady=40)
        card.pack()

        # Logo / title
        tk.Label(card, text="💬", font=(FONT_FAMILY, 42),
                 bg=C["panel"], fg=C["accent"]).pack(pady=(0, 8))
        tk.Label(card, text="PyChatX", font=(FONT_FAMILY, 22, "bold"),
                 bg=C["panel"], fg=C["text"]).pack()
        tk.Label(card, text="Real-time Desktop Messenger",
                 font=(FONT_FAMILY, 10), bg=C["panel"],
                 fg=C["text_dim"]).pack(pady=(2, 24))

        # Server settings (collapsible row)
        srv_frame = tk.Frame(card, bg=C["panel"])
        srv_frame.pack(fill="x", pady=(0, 12))
        tk.Label(srv_frame, text="Server", font=SMALL_FONT,
                 bg=C["panel"], fg=C["text_dim"], width=7, anchor="w").pack(side="left")
        self.host_var = tk.StringVar(value="127.0.0.1")
        self.port_var = tk.StringVar(value="9000")
        h = _entry(srv_frame, width=14, textvariable=self.host_var)
        h.pack(side="left", padx=(0, 6))
        tk.Label(srv_frame, text=":", bg=C["panel"], fg=C["text_dim"]).pack(side="left")
        p = _entry(srv_frame, width=6, textvariable=self.port_var)
        p.pack(side="left", padx=(4, 0))

        # Username
        self._field_row(card, "Username", "user_entry")
        # Password
        self._field_row(card, "Password", "pass_entry", show="•")

        # Error label
        self.err_var = tk.StringVar()
        self.err_lbl = tk.Label(card, textvariable=self.err_var,
                                 font=SMALL_FONT, bg=C["panel"], fg=C["red"],
                                 wraplength=280)
        self.err_lbl.pack(pady=(4, 0))

        # Buttons
        btn_row = tk.Frame(card, bg=C["panel"])
        btn_row.pack(pady=(16, 0), fill="x")
        login_btn = _flat_btn(btn_row, "Login",    self._login,  pad_x=20)
        login_btn.pack(side="left", expand=True, fill="x", padx=(0, 6))
        reg_btn   = _flat_btn(btn_row, "Register", self._register,
                              bg=C["input_bg"], pad_x=20)
        reg_btn.pack(side="left", expand=True, fill="x")

        # Status
        self.status_var = tk.StringVar()
        tk.Label(card, textvariable=self.status_var, font=SMALL_FONT,
                 bg=C["panel"], fg=C["text_dim"]).pack(pady=(8, 0))

        # Enter key bindings
        self.user_entry.bind("<Return>", lambda e: self.pass_entry.focus())
        self.pass_entry.bind("<Return>", lambda e: self._login())
        self.user_entry.focus()

    def _field_row(self, parent, label, attr_name, show=None):
        row = tk.Frame(parent, bg=C["panel"])
        row.pack(fill="x", pady=4)
        tk.Label(row, text=label, font=LABEL_FONT, bg=C["panel"],
                 fg=C["text_dim"], width=9, anchor="w").pack(side="left")
        e = _entry(row, width=22, show=show)
        e.pack(side="left", ipady=5)
        setattr(self, attr_name, e)

    def _login(self):
        self._attempt("login")

    def _register(self):
        self._attempt("register")

    def _attempt(self, action: str):
        host = self.host_var.get().strip()
        port_s = self.port_var.get().strip()
        user = self.user_entry.get().strip()
        pw   = self.pass_entry.get()

        self.err_var.set("")
        if not user:
            self.err_var.set("Username is required.")
            return
        if not pw:
            self.err_var.set("Password is required.")
            return
        try:
            port = int(port_s)
        except ValueError:
            self.err_var.set("Port must be a number.")
            return

        self.status_var.set("Connecting…")
        self.update_idletasks()

        def _do():
            ok, err = self.on_connect(host, port, user, pw, action)
            def _ui():
                self.status_var.set("")
                if not ok:
                    self.err_var.set(err or "Unknown error")
            self.after(0, _ui)

        threading.Thread(target=_do, daemon=True).start()


# ─────────────────────────── Message bubble helpers ──────────────────────────

class MessageBubble:
    """
    Renders a single chat message as a canvas-drawn rounded rectangle.
    Appended into the scrollable message Frame.
    """
    RADIUS    = 14
    SEND_COLOR= C["bubble_sent"]
    RECV_COLOR= C["bubble_recv"]
    MAX_WIDTH = 420

    @staticmethod
    def append(container: tk.Frame, sender: str, text: str,
               ts: float, is_sent: bool,
               image_bytes: bytes = None, voice_bytes: bytes = None,
               file_name: str = None):

        side = "right" if is_sent else "left"
        bg   = MessageBubble.SEND_COLOR if is_sent else MessageBubble.RECV_COLOR

        # Outer row frame
        row = tk.Frame(container, bg=C["panel"])
        row.pack(fill="x", padx=8, pady=2, anchor=side)

        # Bubble content frame
        bubble = tk.Frame(row, bg=bg, padx=10, pady=6)

        if not is_sent:
            tk.Label(bubble, text=sender, font=(FONT_FAMILY, 9, "bold"),
                     bg=bg, fg=C["accent"]).pack(anchor="w")

        if image_bytes and PIL_OK:
            try:
                img = Image.open(io.BytesIO(image_bytes))
                img.thumbnail((280, 200), Image.LANCZOS)
                photo = ImageTk.PhotoImage(img)
                lbl = tk.Label(bubble, image=photo, bg=bg)
                lbl.image = photo  # hold reference
                lbl.pack()
            except Exception:
                pass

        if voice_bytes:
            def _play(vb=voice_bytes):
                _play_wav_bytes(vb)
            btn = _flat_btn(bubble, "▶  Voice Note", _play,
                            bg=_lighten(bg, 15), pad_x=10, pad_y=4,
                            font_=(FONT_FAMILY, 10))
            btn.pack(anchor="w")

        if file_name:
            tk.Label(bubble, text=f"📎 {file_name}", font=MSG_FONT,
                     bg=bg, fg=C["text"], wraplength=MessageBubble.MAX_WIDTH,
                     justify="left").pack(anchor="w")

        if text:
            tk.Label(bubble, text=text, font=MSG_FONT,
                     bg=bg, fg=C["text"],
                     wraplength=MessageBubble.MAX_WIDTH,
                     justify="left").pack(anchor="w")

        # Timestamp
        tk.Label(bubble, text=fmt_time(ts), font=(FONT_FAMILY, 8),
                 bg=bg, fg=_lighten(bg, 50) if is_sent else C["text_muted"]).pack(anchor="e")

        bubble.pack(side=side, anchor=side)


# ─────────────────────────── Emoji Picker ────────────────────────────────────

class EmojiPicker(tk.Toplevel):
    def __init__(self, parent, on_select):
        super().__init__(parent)
        self.on_select = on_select
        self.title("Emoji")
        self.configure(bg=C["panel"])
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self._build()

    def _build(self):
        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=4, pady=4)

        style = ttk.Style()
        style.theme_use("default")
        style.configure("TNotebook", background=C["panel"], borderwidth=0)
        style.configure("TNotebook.Tab", background=C["input_bg"],
                        foreground=C["text_dim"], padding=[8, 4])
        style.map("TNotebook.Tab",
                  background=[("selected", C["accent"])],
                  foreground=[("selected", "white")])

        for group_name, emojis in EMOJI_GROUPS.items():
            frame = tk.Frame(nb, bg=C["panel"])
            nb.add(frame, text=group_name.split()[0])
            cols = 8
            for i, em in enumerate(emojis):
                r, c = divmod(i, cols)
                btn = tk.Label(frame, text=em, font=(FONT_FAMILY, 18),
                               bg=C["panel"], cursor="hand2", padx=4, pady=2)
                btn.grid(row=r, column=c, padx=2, pady=2)
                btn.bind("<Button-1>", lambda e, em=em: self._pick(em))
                btn.bind("<Enter>", lambda e, b=btn: b.config(bg=C["hover"]))
                btn.bind("<Leave>", lambda e, b=btn: b.config(bg=C["panel"]))

    def _pick(self, emoji: str):
        self.on_select(emoji)
        self.destroy()


# ─────────────────────────── Video Window ────────────────────────────────────

class VideoWindow(tk.Toplevel):
    """
    Floating window showing video call feeds.
    Shows the remote peer's video (large) and a local preview (small, bottom-right).
    """
    def __init__(self, parent, peer: str):
        super().__init__(parent)
        self.peer = peer
        self.title(f"Video Call — {peer}")
        self.configure(bg="black")
        self.geometry("640x480")
        self.resizable(True, True)

        # Remote video (fills the window)
        self._remote_lbl = tk.Label(self, bg="black",
                                    text="Waiting for video…", fg=C["text_dim"],
                                    font=MSG_FONT)
        self._remote_lbl.pack(fill="both", expand=True)
        self._remote_photo = None

        # Local preview (small overlay in bottom-right)
        self._local_lbl = tk.Label(self, bg="#1a1a2e", borderwidth=2,
                                   relief="solid")
        self._local_lbl.place(relx=1.0, rely=1.0, x=-10, y=-10,
                              anchor="se", width=160, height=120)
        self._local_photo = None

        # Start local preview capture thread
        self._preview_running = True
        self._preview_thread = threading.Thread(
            target=self._local_preview_loop, daemon=True,
            name="local-preview"
        )
        self._preview_thread.start()

        # Handle window close
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _on_close(self):
        self._preview_running = False
        self.destroy()

    def _local_preview_loop(self):
        """Capture local camera frames for the small preview."""
        try:
            import cv2
            import platform
        except ImportError:
            return

        if platform.system() == "Windows":
            cap = cv2.VideoCapture(0, cv2.CAP_DSHOW)
        else:
            cap = cv2.VideoCapture(0)

        if not cap.isOpened():
            cap = cv2.VideoCapture(0)
        if not cap.isOpened():
            return

        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 160)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 120)

        while self._preview_running:
            ret, frame = cap.read()
            if not ret:
                time.sleep(0.05)
                continue
            try:
                from utils.helpers import cv_frame_to_jpeg
                jpeg = cv_frame_to_jpeg(frame, quality=50)
                if jpeg and PIL_OK:
                    img = Image.open(io.BytesIO(jpeg))
                    img = img.resize((160, 120), Image.LANCZOS)
                    photo = ImageTk.PhotoImage(img)
                    # Schedule UI update on main thread
                    self._local_lbl.after(0, self._set_local_photo, photo)
            except Exception:
                pass
            time.sleep(1 / 10)  # 10 FPS for preview

        cap.release()

    def _set_local_photo(self, photo):
        try:
            if self.winfo_exists():
                self._local_lbl.config(image=photo)
                self._local_photo = photo  # prevent GC
        except Exception:
            pass

    def update_frame(self, jpeg_bytes: bytes):
        """Update the remote video feed from incoming JPEG bytes."""
        if not PIL_OK:
            return
        try:
            img = Image.open(io.BytesIO(jpeg_bytes))
            w = max(self.winfo_width() - 20, 320)
            h = max(self.winfo_height() - 20, 240)
            img = img.resize((w, h), Image.LANCZOS)
            photo = ImageTk.PhotoImage(img)
            self._remote_lbl.config(image=photo, text="")
            self._remote_photo = photo  # prevent GC
        except Exception:
            pass


# ─────────────────────────── Call Notification ───────────────────────────────

class CallNotification(tk.Toplevel):
    def __init__(self, parent, caller: str, call_type: str,
                 on_accept, on_reject):
        super().__init__(parent)
        self.title("Incoming Call")
        self.configure(bg=C["panel"])
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        icon = "📞" if call_type == "audio" else "📹"
        tk.Label(self, text=icon, font=(FONT_FAMILY, 36),
                 bg=C["panel"]).pack(pady=(20, 4))
        tk.Label(self, text=f"{caller} is calling…",
                 font=TITLE_FONT, bg=C["panel"], fg=C["text"]).pack()
        btn_row = tk.Frame(self, bg=C["panel"])
        btn_row.pack(pady=16, padx=24)
        _flat_btn(btn_row, "✅ Accept", on_accept,
                  bg=C["green"], fg="black").pack(side="left", padx=8)
        _flat_btn(btn_row, "❌ Decline", on_reject,
                  bg=C["red"]).pack(side="left", padx=8)


# ─────────────────────────── Voice Recorder ──────────────────────────────────

class VoiceRecorder:
    """Records audio to a WAV bytes buffer using PyAudio."""
    def __init__(self):
        self._frames = []
        self._stream = None
        self._pa     = None
        self._recording = False

    def start(self) -> bool:
        if not pyaudio_available():
            return False
        import pyaudio
        pa = get_pyaudio()
        try:
            stream = pa.open(
                format=pyaudio.paInt16,
                channels=1, rate=16000, input=True,
                frames_per_buffer=1024,
            )
        except Exception as e:
            return False
        self._pa     = pa
        self._stream = stream
        self._frames = []
        self._recording = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return True

    def _loop(self):
        while self._recording:
            try:
                data = self._stream.read(1024, exception_on_overflow=False)
                self._frames.append(data)
            except Exception:
                break

    def stop(self) -> bytes:
        self._recording = False
        if self._stream:
            self._stream.stop_stream()
            self._stream.close()
        import wave
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)  # paInt16 = 2 bytes
            wf.setframerate(16000)
            wf.writeframes(b"".join(self._frames))
        return buf.getvalue()


def _play_wav_bytes(wav_bytes: bytes):
    """Play WAV bytes using PyAudio in a thread."""
    if not pyaudio_available():
        messagebox.showinfo("Playback", "PyAudio not available.")
        return
    def _do():
        import wave, pyaudio
        try:
            buf = io.BytesIO(wav_bytes)
            with wave.open(buf, "rb") as wf:
                pa = pyaudio.PyAudio()
                stream = pa.open(
                    format=pa.get_format_from_width(wf.getsampwidth()),
                    channels=wf.getnchannels(),
                    rate=wf.getframerate(),
                    output=True,
                )
                data = wf.readframes(1024)
                while data:
                    stream.write(data)
                    data = wf.readframes(1024)
                stream.stop_stream()
                stream.close()
                pa.terminate()
        except Exception as e:
            pass
    threading.Thread(target=_do, daemon=True).start()


# ─────────────────────────── Main App Window ─────────────────────────────────

class ChatApp(tk.Frame):
    def __init__(self, master: tk.Tk, client: ChatClient):
        super().__init__(master, bg=C["bg"])
        self.master   = master
        self.client   = client
        self._selected_user: Optional[str] = None
        self._user_frames: dict = {}         # username → sidebar frame
        self._call_notif: Optional[tk.Toplevel] = None
        self._video_win:  Optional[VideoWindow]  = None
        self._recorder    = VoiceRecorder()
        self._recording   = False
        self._ui_queue: queue.Queue = queue.Queue()

        # Message history per peer: list of dicts
        self._history: dict = {}  # peer → [msg_dict, ...]

        self._build_layout()
        self._register_callbacks()
        self.pack(fill="both", expand=True)
        self._pump_ui_queue()

    # ── layout ───────────────────────────────────────────────────────────────

    def _build_layout(self):
        # Sidebar
        self._sidebar = tk.Frame(self, bg=C["sidebar"], width=220)
        self._sidebar.pack(side="left", fill="y")
        self._sidebar.pack_propagate(False)
        self._build_sidebar()

        # Right pane
        right = tk.Frame(self, bg=C["panel"])
        right.pack(side="left", fill="both", expand=True)

        self._top_bar = tk.Frame(right, bg=C["top_bar"], height=56)
        self._top_bar.pack(fill="x")
        self._top_bar.pack_propagate(False)
        self._build_top_bar()

        # Message area (canvas + scrollbar for true smooth scroll)
        msg_container = tk.Frame(right, bg=C["panel"])
        msg_container.pack(fill="both", expand=True)

        self._canvas = tk.Canvas(msg_container, bg=C["panel"],
                                  highlightthickness=0)
        self._scrollbar = ttk.Scrollbar(msg_container, orient="vertical",
                                         command=self._canvas.yview)
        self._canvas.configure(yscrollcommand=self._scrollbar.set)
        self._scrollbar.pack(side="right", fill="y")
        self._canvas.pack(side="left", fill="both", expand=True)

        self._msg_frame = tk.Frame(self._canvas, bg=C["panel"])
        self._canvas_window = self._canvas.create_window(
            (0, 0), window=self._msg_frame, anchor="nw"
        )
        self._msg_frame.bind("<Configure>", self._on_frame_configure)
        self._canvas.bind("<Configure>", self._on_canvas_configure)
        # Mouse wheel
        self._canvas.bind_all("<MouseWheel>",    self._on_mousewheel)
        self._canvas.bind_all("<Button-4>",      self._on_mousewheel)
        self._canvas.bind_all("<Button-5>",      self._on_mousewheel)

        self._build_input_bar(right)

    def _build_sidebar(self):
        # Header
        hdr = tk.Frame(self._sidebar, bg=C["sidebar"], pady=12)
        hdr.pack(fill="x")
        tk.Label(hdr, text="💬 PyChatX", font=(FONT_FAMILY, 13, "bold"),
                 bg=C["sidebar"], fg=C["text"]).pack(padx=12, anchor="w")
        me_lbl_text = f"● {self.client.username}"
        tk.Label(hdr, text=me_lbl_text, font=(FONT_FAMILY, 9),
                 bg=C["sidebar"], fg=C["green"]).pack(padx=12, anchor="w")

        tk.Frame(self._sidebar, bg=C["divider"], height=1).pack(fill="x")

        tk.Label(self._sidebar, text="ONLINE USERS",
                 font=(FONT_FAMILY, 8, "bold"),
                 bg=C["sidebar"], fg=C["text_muted"],
                 padx=12, pady=6).pack(anchor="w")

        # Scrollable user list
        self._user_list_frame = tk.Frame(self._sidebar, bg=C["sidebar"])
        self._user_list_frame.pack(fill="both", expand=True)

        # Bottom: my name + disconnect
        btm = tk.Frame(self._sidebar, bg=C["sidebar"], pady=8)
        btm.pack(fill="x", side="bottom")
        tk.Frame(btm, bg=C["divider"], height=1).pack(fill="x", pady=(0, 8))
        _flat_btn(btm, "⏻  Disconnect", self._do_disconnect,
                  bg=C["input_bg"], fg=C["red"],
                  font_=(FONT_FAMILY, 9), pad_x=12, pad_y=4
                  ).pack(padx=8, anchor="w")

    def _build_top_bar(self):
        for w in self._top_bar.winfo_children():
            w.destroy()
        self._peer_lbl = tk.Label(self._top_bar, text="Select a user →",
                                   font=TITLE_FONT,
                                   bg=C["top_bar"], fg=C["text"])
        self._peer_lbl.pack(side="left", padx=16)

        # Right-side buttons
        right = tk.Frame(self._top_bar, bg=C["top_bar"])
        right.pack(side="right", padx=12)

        self._call_btn  = _flat_btn(right, "📞 Voice", self._start_audio_call,
                                     bg=C["input_bg"], pad_x=10, pad_y=4,
                                     font_=(FONT_FAMILY, 10))
        self._call_btn.pack(side="left", padx=4)

        self._vcall_btn = _flat_btn(right, "📹 Video", self._start_video_call,
                                     bg=C["input_bg"], pad_x=10, pad_y=4,
                                     font_=(FONT_FAMILY, 10))
        self._vcall_btn.pack(side="left", padx=4)

        self._end_btn   = _flat_btn(right, "📵 End Call", self._end_call,
                                     bg=C["red"], pad_x=10, pad_y=4,
                                     font_=(FONT_FAMILY, 10))
        # not packed initially — shown only during call

    def _build_input_bar(self, parent):
        bar = tk.Frame(parent, bg=C["input_bg"], pady=8)
        bar.pack(fill="x", padx=0, side="bottom")

        # Left icons
        icon_frame = tk.Frame(bar, bg=C["input_bg"])
        icon_frame.pack(side="left", padx=(10, 0))

        _icon_btn(icon_frame, "😀", self._open_emoji, size=16).pack(side="left", padx=2)
        _icon_btn(icon_frame, "📎", self._attach_file, size=16).pack(side="left", padx=2)

        # Voice record toggle
        self._record_btn = tk.Label(icon_frame, text="🎤",
                                     font=(FONT_FAMILY, 16),
                                     bg=C["input_bg"], fg=C["text"],
                                     cursor="hand2")
        self._record_btn.pack(side="left", padx=2)
        self._record_btn.bind("<Button-1>", lambda e: self._toggle_record())

        # Text input (multi-line)
        self._input_text = tk.Text(bar, height=3,
                                    bg=C["input_bg"], fg=C["text"],
                                    insertbackground=C["text"],
                                    relief="flat", font=MSG_FONT,
                                    wrap="word",
                                    highlightthickness=0,
                                    padx=8, pady=4)
        self._input_text.pack(side="left", fill="x", expand=True, padx=8)
        self._input_text.bind("<Return>", self._on_enter_key)
        self._input_text.bind("<Shift-Return>", lambda e: None)  # allow newline

        # Placeholder
        self._placeholder = "Message…"
        self._input_text.insert("1.0", self._placeholder)
        self._input_text.config(fg=C["text_muted"])
        self._input_text.bind("<FocusIn>",  self._clear_placeholder)
        self._input_text.bind("<FocusOut>", self._restore_placeholder)

        # Send button
        _flat_btn(bar, "Send ➤", self._send_message,
                  pad_x=14, pad_y=8).pack(side="left", padx=(0, 10))

    # ── sidebar user items ────────────────────────────────────────────────────

    def _refresh_user_list(self, users: list):
        # Remove stale
        current = set(self._user_frames.keys())
        incoming = set(users)
        for u in current - incoming:
            self._user_frames[u].destroy()
            del self._user_frames[u]
        # Add new
        for u in users:
            if u not in self._user_frames:
                self._add_user_row(u)
        # Reorder
        for u in users:
            self._user_frames[u].pack(fill="x", padx=6, pady=2)

    def _add_user_row(self, username: str):
        frame = tk.Frame(self._user_list_frame, bg=C["sidebar"],
                          cursor="hand2", pady=6, padx=8)
        frame.bind("<Button-1>", lambda e, u=username: self._select_user(u))

        tk.Label(frame, text="●", font=(FONT_FAMILY, 10),
                 bg=C["sidebar"], fg=C["green"]).pack(side="left", padx=(0, 6))
        tk.Label(frame, text=username, font=(FONT_FAMILY, 11),
                 bg=C["sidebar"], fg=C["text"]).pack(side="left")

        def _hover_enter(e, f=frame):
            if self._selected_user != username:
                f.config(bg=C["hover"])
                for c in f.winfo_children():
                    c.config(bg=C["hover"])
        def _hover_leave(e, f=frame):
            if self._selected_user != username:
                f.config(bg=C["sidebar"])
                for c in f.winfo_children():
                    c.config(bg=C["sidebar"])

        frame.bind("<Enter>", _hover_enter)
        frame.bind("<Leave>", _hover_leave)
        for child in frame.winfo_children():
            child.bind("<Button-1>", lambda e, u=username: self._select_user(u))
            child.bind("<Enter>", _hover_enter)
            child.bind("<Leave>", _hover_leave)

        self._user_frames[username] = frame

    def _select_user(self, username: str):
        # Deselect old
        if self._selected_user and self._selected_user in self._user_frames:
            old_f = self._user_frames[self._selected_user]
            old_f.config(bg=C["sidebar"])
            for c in old_f.winfo_children():
                c.config(bg=C["sidebar"])

        self._selected_user = username
        if username in self._user_frames:
            f = self._user_frames[username]
            f.config(bg=C["selected"])
            for c in f.winfo_children():
                c.config(bg=C["selected"])

        self._peer_lbl.config(text=f"💬 {username}")
        self._clear_messages()
        # Replay history
        for msg in self._history.get(username, []):
            self._render_message(msg)

    # ── message area ─────────────────────────────────────────────────────────

    def _clear_messages(self):
        for w in self._msg_frame.winfo_children():
            w.destroy()

    def _render_message(self, msg: dict):
        is_sent = msg["sender"] == self.client.username
        MessageBubble.append(
            self._msg_frame,
            sender      = msg["sender"],
            text        = msg.get("text", ""),
            ts          = msg.get("ts", time.time()),
            is_sent     = is_sent,
            image_bytes = msg.get("image_bytes"),
            voice_bytes = msg.get("voice_bytes"),
            file_name   = msg.get("file_name"),
        )
        self._scroll_to_bottom()

    def _add_message(self, peer: str, msg: dict):
        """Store in history and render if peer is selected."""
        history = self._history.setdefault(peer, [])
        history.append(msg)
        if peer == self._selected_user:
            self._render_message(msg)

    # ── scrolling ────────────────────────────────────────────────────────────

    def _on_frame_configure(self, event):
        self._canvas.configure(scrollregion=self._canvas.bbox("all"))

    def _on_canvas_configure(self, event):
        self._canvas.itemconfig(self._canvas_window, width=event.width)

    def _on_mousewheel(self, event):
        if event.num == 4 or event.delta > 0:
            self._canvas.yview_scroll(-2, "units")
        elif event.num == 5 or event.delta < 0:
            self._canvas.yview_scroll(2, "units")

    def _scroll_to_bottom(self):
        self._canvas.update_idletasks()
        self._canvas.yview_moveto(1.0)

    # ── send message ─────────────────────────────────────────────────────────

    def _on_enter_key(self, event):
        # Shift+Enter → newline; plain Enter → send
        if not (event.state & 0x1):  # Shift not held
            self._send_message()
            return "break"

    def _send_message(self):
        if not self._selected_user:
            messagebox.showwarning("No user selected", "Select a user from the left panel.")
            return
        text = self._get_input_text().strip()
        if not text:
            return
        self._clear_input()
        self.client.send_message(self._selected_user, text)
        msg = {
            "sender": self.client.username,
            "text":   text,
            "ts":     time.time(),
        }
        self._add_message(self._selected_user, msg)

    def _get_input_text(self) -> str:
        t = self._input_text.get("1.0", "end-1c")
        if t == self._placeholder:
            return ""
        return t

    def _clear_input(self):
        self._input_text.delete("1.0", "end")

    def _clear_placeholder(self, event):
        if self._input_text.get("1.0", "end-1c") == self._placeholder:
            self._input_text.delete("1.0", "end")
            self._input_text.config(fg=C["text"])

    def _restore_placeholder(self, event):
        if not self._input_text.get("1.0", "end-1c").strip():
            self._input_text.insert("1.0", self._placeholder)
            self._input_text.config(fg=C["text_muted"])

    # ── emoji ────────────────────────────────────────────────────────────────

    def _open_emoji(self):
        def _insert(em):
            self._clear_placeholder(None)
            self._input_text.insert("insert", em)
            self._input_text.config(fg=C["text"])
        EmojiPicker(self.master, _insert)

    # ── file attachment ───────────────────────────────────────────────────────

    def _attach_file(self):
        if not self._selected_user:
            messagebox.showwarning("No user selected", "Select a user first.")
            return
        path = filedialog.askopenfilename()
        if not path:
            return
        from utils.helpers import is_image, file_mime
        peer = self._selected_user
        # Optimistically show in UI
        fname = os.path.basename(path)
        msg = {
            "sender":    self.client.username,
            "ts":        time.time(),
            "file_name": fname,
            "text":      "",
        }
        if is_image(path):
            with open(path, "rb") as f:
                raw = f.read()
            msg["image_bytes"] = resize_image_bytes(raw)
            msg["file_name"]   = None
        self._add_message(peer, msg)

        def _progress(pct):
            pass  # could update a progress bar
        self.client.send_file(peer, path, _progress)

    # ── voice recording ───────────────────────────────────────────────────────

    def _toggle_record(self):
        if not self._selected_user:
            messagebox.showwarning("No user selected", "Select a user first.")
            return
        if not self._recording:
            if not pyaudio_available():
                messagebox.showinfo("Unavailable",
                    "PyAudio is not installed.\n\npip install pyaudio")
                return
            if self._recorder.start():
                self._recording = True
                self._record_btn.config(fg=C["red"])
        else:
            wav = self._recorder.stop()
            self._recording = False
            self._record_btn.config(fg=C["text"])
            if wav:
                self.client.send_voice_note(self._selected_user, wav)
                msg = {
                    "sender":      self.client.username,
                    "ts":          time.time(),
                    "voice_bytes": wav,
                    "text":        "",
                }
                self._add_message(self._selected_user, msg)

    # ── calls ────────────────────────────────────────────────────────────────

    def _start_audio_call(self):
        if not self._selected_user:
            messagebox.showwarning("No user", "Select a user first.")
            return
        self.client.start_call(self._selected_user, "audio")
        self._show_end_call_btn()
        self._peer_lbl.config(text=f"📞 Calling {self._selected_user}…")

    def _start_video_call(self):
        if not self._selected_user:
            messagebox.showwarning("No user", "Select a user first.")
            return
        self.client.start_call(self._selected_user, "video")
        self._show_end_call_btn()
        self._peer_lbl.config(text=f"📹 Calling {self._selected_user}…")

    def _end_call(self):
        self.client.end_call()
        self._hide_end_call_btn()
        if self._video_win:
            self._video_win._preview_running = False  # stop local preview thread
            self._video_win.destroy()
            self._video_win = None
        if self._selected_user:
            self._peer_lbl.config(text=f"💬 {self._selected_user}")

    def _show_end_call_btn(self):
        self._call_btn.pack_forget()
        self._vcall_btn.pack_forget()
        self._end_btn.pack(side="left", padx=4)

    def _hide_end_call_btn(self):
        self._end_btn.pack_forget()
        self._call_btn.pack(side="left", padx=4)
        self._vcall_btn.pack(side="left", padx=4)

    # ── callbacks from client_core ────────────────────────────────────────────

    def _register_callbacks(self):
        c = self.client
        c.on_message       = self._cb_message
        c.on_user_list     = self._cb_user_list
        c.on_file_start    = self._cb_file_start
        c.on_file_progress = self._cb_file_progress
        c.on_file_done     = self._cb_file_done
        c.on_voice_note    = self._cb_voice_note
        c.on_call_request  = self._cb_call_request
        c.on_call_accepted = self._cb_call_accepted
        c.on_call_rejected = self._cb_call_rejected
        c.on_call_ended    = self._cb_call_ended
        c.on_audio_chunk   = None  # handled internally in client_core
        c.on_video_chunk   = self._cb_video_chunk
        c.on_disconnect    = self._cb_disconnect

    def _cb_message(self, sender, text, ts):
        peer = sender
        msg  = {"sender": sender, "text": text, "ts": ts}
        self._ui_queue.put(("add_message", peer, msg))

    def _cb_user_list(self, users):
        self._ui_queue.put(("user_list", users))

    def _cb_file_start(self, tr: IncomingTransfer):
        self._ui_queue.put(("file_start", tr))

    def _cb_file_progress(self, tid, pct):
        pass  # could update progress indicator

    def _cb_file_done(self, tr: IncomingTransfer, data: bytes):
        self._ui_queue.put(("file_done", tr, data))

    def _cb_voice_note(self, sender, wav_bytes):
        self._ui_queue.put(("voice_note", sender, wav_bytes))

    def _cb_call_request(self, caller, call_type):
        self._ui_queue.put(("call_request", caller, call_type))

    def _cb_call_accepted(self):
        self._ui_queue.put(("call_accepted",))

    def _cb_call_rejected(self):
        self._ui_queue.put(("call_rejected",))

    def _cb_call_ended(self):
        self._ui_queue.put(("call_ended",))

    def _cb_video_chunk(self, jpeg_bytes):
        self._ui_queue.put(("video_chunk", jpeg_bytes))

    def _cb_disconnect(self):
        self._ui_queue.put(("disconnected",))

    # ── UI queue pump (safe Tk thread marshalling) ────────────────────────────

    def _pump_ui_queue(self):
        try:
            while True:
                item = self._ui_queue.get_nowait()
                self._handle_ui_event(item)
        except queue.Empty:
            pass
        self.after(50, self._pump_ui_queue)

    def _handle_ui_event(self, item):
        kind = item[0]

        if kind == "add_message":
            _, peer, msg = item
            self._add_message(peer, msg)

        elif kind == "user_list":
            _, users = item
            self._refresh_user_list(users)

        elif kind == "file_start":
            _, tr = item
            msg = {
                "sender":    tr.sender,
                "ts":        time.time(),
                "file_name": f"{tr.filename} — receiving…",
                "text":      "",
            }
            self._add_message(tr.sender, msg)

        elif kind == "file_done":
            _, tr, data = item
            from utils.helpers import is_image
            msg = {
                "sender": tr.sender,
                "ts":     time.time(),
                "text":   "",
            }
            if tr.mime.startswith("image/"):
                msg["image_bytes"] = resize_image_bytes(data)
            else:
                msg["file_name"] = tr.filename
                # Offer save dialog
                self._offer_save(tr.filename, data)
            self._add_message(tr.sender, msg)

        elif kind == "voice_note":
            _, sender, wav = item
            msg = {
                "sender":      sender,
                "ts":          time.time(),
                "voice_bytes": wav,
                "text":        "",
            }
            self._add_message(sender, msg)

        elif kind == "call_request":
            _, caller, call_type = item
            if self._call_notif:
                self._call_notif.destroy()
            self._call_notif = CallNotification(
                self.master, caller, call_type,
                on_accept=self._accept_call,
                on_reject=self._reject_call,
            )

        elif kind == "call_accepted":
            self._peer_lbl.config(
                text=f"{'📞' if self.client.call.call_type=='audio' else '📹'} In call with {self.client.call.peer}"
            )
            if self.client.call.call_type == "video":
                self._video_win = VideoWindow(self.master, self.client.call.peer or "")

        elif kind == "call_rejected":
            self._hide_end_call_btn()
            if self._selected_user:
                self._peer_lbl.config(text=f"💬 {self._selected_user}")
            messagebox.showinfo("Call", "Call was declined.")

        elif kind == "call_ended":
            self._hide_end_call_btn()
            if self._video_win:
                self._video_win._preview_running = False
                self._video_win.destroy()
                self._video_win = None
            if self._selected_user:
                self._peer_lbl.config(text=f"💬 {self._selected_user}")

        elif kind == "video_chunk":
            _, jpeg = item
            if self._video_win and self._video_win.winfo_exists():
                self._video_win.update_frame(jpeg)

        elif kind == "disconnected":
            messagebox.showerror("Disconnected",
                "Connection to server lost.\nPlease restart the application.")
            self.master.quit()

    # ── call helpers ─────────────────────────────────────────────────────────

    def _accept_call(self):
        if self._call_notif:
            self._call_notif.destroy()
            self._call_notif = None
        # Select the calling peer
        peer = self.client.call.peer
        if peer and peer not in self._user_frames:
            self._add_user_row(peer)
        if peer:
            self._select_user(peer)
        self.client.accept_call()
        self._show_end_call_btn()
        if self.client.call.call_type == "video":
            self._video_win = VideoWindow(self.master, peer or "")

    def _reject_call(self):
        if self._call_notif:
            self._call_notif.destroy()
            self._call_notif = None
        self.client.reject_call()

    # ── file save ────────────────────────────────────────────────────────────

    def _offer_save(self, filename: str, data: bytes):
        save = messagebox.askyesno("File received",
            f"Received '{filename}'. Save to disk?")
        if save:
            dest = filedialog.asksaveasfilename(initialfile=filename)
            if dest:
                with open(dest, "wb") as f:
                    f.write(data)

    # ── disconnect ───────────────────────────────────────────────────────────

    def _do_disconnect(self):
        self.client.disconnect()
        self.master.quit()


# ─────────────────────────── Application bootstrap ───────────────────────────

class App:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("PyChatX")
        self.root.geometry("1060x680")
        self.root.minsize(760, 520)
        self.root.configure(bg=C["bg"])
        self._client: Optional[ChatClient] = None
        self._login_screen: Optional[LoginScreen] = None
        self._chat_app:     Optional[ChatApp]     = None
        self._show_login()

    def _show_login(self):
        if self._chat_app:
            self._chat_app.pack_forget()
        self._login_screen = LoginScreen(self.root, self._on_connect)

    def _on_connect(self, host, port, username, password, action) -> tuple:
        client = ChatClient(host, port)
        ok, err = client.connect(username, password, action)
        if ok:
            def _build():
                self._client = client
                if self._login_screen:
                    self._login_screen.destroy()
                self._chat_app = ChatApp(self.root, client)
                self.root.title(f"PyChatX — {username}")
            self.root.after(0, _build)
        return ok, err

    def run(self):
        self.root.mainloop()


def main():
    import argparse
    parser = argparse.ArgumentParser(description="PyChatX Client")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    args = parser.parse_args()

    # Configure client-side logging so all debug/info messages are visible
    logging.basicConfig(
        level=logging.DEBUG,
        format="%(asctime)s [CLIENT] %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    app = App()
    app.run()


if __name__ == "__main__":
    main()
