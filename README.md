# PyChatX — Real-time Desktop Chat Application

A modern multi-client desktop chat system built with Python.  
Features: real-time messaging, file transfer, voice notes, voice calls, video calls.

---

## Architecture

```
┌─────────────┐         TCP (port 9000)        ┌─────────────┐
│  Client A   │ ◄────────────────────────────► │             │
│  ui.py      │                                 │  server.py  │
│  client.py  │                                 │             │
│  client_core│ ◄────────────────────────────► │  (routes    │
└─────────────┘                                 │   frames    │
                                                │   to peers) │
┌─────────────┐         TCP (port 9000)        │             │
│  Client B   │ ◄────────────────────────────► │             │
└─────────────┘                                 └─────────────┘
```

### File structure

```
chatapp/
├── server.py          Server: accept, auth, route
├── client.py          Entry point → launches UI
├── client_core.py     All client logic (no UI)
├── networking.py      Protocol framing + Connection class
├── ui.py              Full Tkinter UI
├── requirements.txt
└── utils/
    └── helpers.py     Shared utilities
```

### Why threading (not asyncio)?

Tkinter's mainloop runs in the main thread; asyncio would require bridging its
event loop with Tk's.  Threading is simpler here:

- One dedicated recv thread per Connection  
- One heartbeat thread per Connection  
- Capture threads for audio/video (when streaming)  
- UI updates are marshalled through a thread-safe `queue.Queue`, pumped every
  50 ms by `root.after()` — the only safe way to update Tkinter from threads.

---

## Protocol

All frames are **length-prefixed JSON** (4-byte big-endian length + UTF-8 body).

Binary payloads (file chunks, audio/video chunks) use a hybrid format:

```
[4-byte length][JSON header\n][raw bytes]
```

The JSON header contains a `chunk_size` field so the receiver reads exactly
that many bytes after the newline.

### Frame types

| type | direction | description |
|------|-----------|-------------|
| `login` / `register` | client→server | Authentication |
| `auth_response` | server→client | `{ok: bool, error?: str}` |
| `message` | client↔server↔client | Text chat |
| `user_list` | server→client | Online users list |
| `file_meta` | client→server→client | File transfer start |
| `file_chunk` | client→server→client | Binary chunk |
| `file_end` | client→server→client | Transfer complete |
| `voice_note` | client→server→client | Base64 WAV |
| `call_request` | client→server→client | Initiate call |
| `call_accept` | client→server→client | Accept call |
| `call_reject` | client→server→client | Decline call |
| `call_end` | client→server→client | Hang up |
| `audio_chunk` | client→server→client | Raw PCM binary |
| `video_chunk` | client→server→client | JPEG binary |
| `ping` / `pong` | both | Heartbeat |

---

## Why the original app had bugs (diagnosis)

### Random disconnects
No heartbeat mechanism.  TCP can silently drop half-open connections.
**Fix**: `Connection` now sends a ping every 15 s and disconnects if no pong
arrives within 45 s.

### Second user not appearing
The server broadcast `user_list` only on new connection, but without locking.
Race condition: second client finished handshake before first client's recv-loop
was ready.  **Fix**: broadcast happens after `_clients` dict is updated under
the lock; client-side list is rebuilt from scratch on every `user_list` frame.

### Audio "unavailable"
PyAudio import was attempted at module load time; failure crashed the module.
**Fix**: `pyaudio_available()` lazily tests the import and returns `False`
gracefully; all audio paths check this flag.

### No real audio/video streaming
Original code sent a "call_accept" frame but never opened capture streams.
**Fix**: `_start_streaming()` is called on `call_accept` from both sides,
opening PyAudio streams and OpenCV capture in dedicated threads.  Raw bytes are
sent as binary frames through the relay server.

### No End Call button
**Fix**: `_end_btn` is hidden by default; `_show_end_call_btn()` swaps it in
when a call starts.

### Password field not accessible
Tkinter `Entry` with `show="*"` was being overridden by a bad config call.
**Fix**: `_entry(show="•")` sets it correctly and is never touched afterwards.

### Chat not scrolling
Using a plain `Frame` inside `ScrolledText` caused the bubble frames to overflow.
**Fix**: Messages are placed inside a `Frame` embedded in a `Canvas` widget with
a proper `Scrollbar`.  `<Configure>` events update `scrollregion`.  Mouse wheel
is bound globally.

---

## Installation

```bash
# 1. Clone / copy project
cd chatapp

# 2. Install dependencies
pip install Pillow
pip install pyaudio        # optional: voice features
pip install opencv-python  # optional: video calls

# Ubuntu audio:
sudo apt install portaudio19-dev python3-pyaudio

# macOS audio:
brew install portaudio && pip install pyaudio
```

---

## Running

### 1. Start the server

```bash
python server.py
# Optional:
python server.py --host 0.0.0.0 --port 9000
```

### 2. Start client(s)

```bash
# In one terminal (or machine):
python client.py

# In another terminal:
python client.py
```

Each client opens the login screen.  
Use **Register** on first run, then **Login** for subsequent connections.

> For two users on the same machine, open two terminals and register different
> usernames (e.g., `alice` / `bob`).

---

## Feature availability by dependency

| Feature | Requires |
|---------|---------|
| Text chat | Python stdlib only |
| File transfer | Python stdlib only |
| Image preview | Pillow |
| Voice notes | PyAudio + Pillow |
| Voice calls | PyAudio |
| Video calls | OpenCV + Pillow |

The app starts and works for text/file even without optional packages.
Missing packages degrade gracefully with informative messages.

---

## Extending

- **Persistence**: Replace the in-memory `_credentials` dict in `server.py`
  with SQLite (`sqlite3` stdlib).
- **Encryption**: Wrap the socket in `ssl.wrap_socket()` for TLS.
- **Group chat**: Add a `broadcast` type; server fans out to all online users.
- **Read receipts**: Add `message_id` to frames; receiver sends back `ack`.
- **Push notifications**: Server writes to a Redis pub/sub channel; a daemon
  sends desktop notifications.
