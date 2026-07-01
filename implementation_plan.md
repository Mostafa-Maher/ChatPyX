# Fix PyChatX Critical Bugs: Messaging, User Sync, and Video Calls

## Root Cause Analysis

After thorough code review, here are the **root causes** of all three issues:

---

### 🔴 Bug 1: Messages NOT Being Sent or Received

**Root Cause: Race condition in `Connection.__init__` + heartbeat timeout kills connections**

1. **Heartbeat kills fresh connections**: The `_heartbeat_loop` initializes `_last_pong = time.monotonic()` at `Connection` creation. But the first heartbeat ping fires after `HEARTBEAT_INTERVAL` (15s). If the **remote end** doesn't respond to pings with pongs fast enough — or if there's a slight race — `_last_pong` goes stale. However, the bigger issue is that **pong replies are handled correctly**, so this is secondary.

2. **The REAL messaging bug**: In [networking.py L68](file:///d:/chat-app/networking.py#L68), `recv_frame()` detects binary frames by checking `if text.endswith("\n")`. But **regular JSON frames** that happen to end with a newline (e.g. from `json.dumps` with certain formatters, or from OS-level buffering artifacts) will be **misinterpreted as binary frames**, causing `json.loads(text.strip())` to try reading `chunk_size` bytes that don't exist — blocking the recv loop forever.

3. **No send-lock contention safeguard**: The `Connection._lock` protects sends, but if `_heartbeat_loop` sends a ping while the main thread is mid-send, the lock is properly acquired. However, `send_frame` inside the heartbeat thread can fail silently and trigger `_disconnect()` which sets `_alive = False`, killing the connection before the client realizes.

4. **`send_binary_frame` always appends `\n`**: This is the framing signal for binary data. But the `\n` detection in `recv_frame` is fragile — a JSON payload containing a trailing newline (from encoding) would be misinterpreted.

---

### 🔴 Bug 2: User List One-Directional (First Client Sees Second, But Not Vice Versa)

**Root Cause: Race condition between `_broadcast_user_list()` and `Connection` recv-loop startup**

In [server.py L128-144](file:///d:/chat-app/server.py#L128-L144):

```python
send_frame(sock, {"type": "auth_response", "ok": True})
sock.settimeout(None)

conn = Connection(sock, ...)  # This starts recv-loop thread
session = ClientSession(username, conn)
self._clients[username] = session
# ... lock released ...

time.sleep(0.05)  # "Small sleep ensures the new client's recv-loop is ready"
self._broadcast_user_list()
```

**The problem**: 
- `Connection.__init__` starts the recv-loop thread, but that thread needs CPU time to actually begin its `recv_frame()` call.
- The `time.sleep(0.05)` is a **racy hope** — on a loaded system, 50ms isn't guaranteed to be enough.
- More critically: The **newly connected client's `Connection`** object is created and stored in `self._clients` **inside the lock**. The broadcast happens **outside** the lock. But the NEW client's `Connection` recv-loop may not have started listening yet when the broadcast fires.
- The **existing clients** receive the broadcast fine (their recv loops are already running).
- Result: Client A (already online) gets the updated list showing Client B. Client B's recv-loop hasn't started fast enough, so it **misses** the `user_list` broadcast entirely.

The `time.sleep(0.05)` "fix" is unreliable and race-prone.

---

### 🔴 Bug 3: Video Calls Don't Access Camera / No Video Stream

**Root Cause: `_start_streaming()` is only called by the call ACCEPTOR, but video capture requires BOTH sides to stream**

In [client_core.py L243](file:///d:/chat-app/client_core.py#L243):
```python
def accept_call(self):
    ...
    self._start_streaming()  # ← Only the acceptor starts streaming
```

In [client_core.py L432-436](file:///d:/chat-app/client_core.py#L432-L436):
```python
elif t == "call_accept":
    self.call.status = CallState.ACTIVE
    self._start_streaming()  # ← The caller also starts streaming here
```

This part actually looks correct for **both sides**. Let me re-examine...

The **actual** video failure has multiple causes:

1. **`_video_capture_loop` opens camera with `cv2.VideoCapture(0)`** — on some Windows systems, this requires the `cv2.CAP_DSHOW` backend flag. Without it, `cap.isOpened()` returns `False` immediately.

2. **Video frames sent via `send_binary()` but server relay checks `frame.pop("_raw", None)`** — In [server.py L188](file:///d:/chat-app/server.py#L188):
   ```python
   elif msg_type in ("audio_chunk", "video_chunk"):
       raw = frame.pop("_raw", None)
       if raw and receiver:
           ...
           target.conn.send_binary(frame, raw)
   ```
   The server expects `_raw` in the frame dict, but `_raw` is **only set by `recv_frame()`** when it detects a binary frame. The binary frame detection relies on the `\n` detection — if that's broken (see Bug 1), `_raw` is never populated, and video chunks are silently dropped.

3. **No `VideoWindow` is created for the caller when the callee accepts** — In [ui.py L1052-1057](file:///d:/chat-app/ui.py#L1052-L1057), the caller creates a `VideoWindow` upon receiving `call_accepted`. This looks correct. But if the `call_accepted` event is lost due to Bug 1's framing issue, no window opens.

4. **The `_video_capture_loop` sleep is `1/15`** which is correct for 15 FPS, but combined with the framing bugs, frames never arrive.

**Summary**: Video failure is a cascading effect of Bug 1's binary framing issues, plus Windows camera backend issues.

---

## Proposed Changes

### Component 1: Networking Layer

#### [MODIFY] [networking.py](file:///d:/chat-app/networking.py)

Fix the binary framing protocol to be **unambiguous**:

1. **Use a frame-type byte prefix** instead of relying on trailing `\n` detection:
   - `0x01` (1 byte) = text JSON frame
   - `0x02` (1 byte) = binary frame (JSON header + raw payload)
   
2. **Binary frame format**: `[1-byte type=0x02][4-byte header_len][JSON header][4-byte raw_len][raw bytes]`
3. **Text frame format**: `[1-byte type=0x01][4-byte len][JSON bytes]`

4. **Add proper error handling** in `_recv_exactly` to distinguish between EOF and error.

5. **Fix heartbeat**: Ensure `_disconnect` is idempotent and thread-safe with a `threading.Lock`.

---

### Component 2: Server

#### [MODIFY] [server.py](file:///d:/chat-app/server.py)

1. **Fix the user-list race**: After creating the `Connection` and registering the user, **send the user list directly to the new client's socket** before relying on the broadcast. Then broadcast to all others.

2. **Add a dedicated "welcome" frame** sent directly to the newly connected client containing the current user list — this bypasses the recv-loop race entirely.

3. **Remove the fragile `time.sleep(0.05)`**.

---

### Component 3: Client Core

#### [MODIFY] [client_core.py](file:///d:/chat-app/client_core.py)

1. **Fix video capture**: Use `cv2.VideoCapture(0, cv2.CAP_DSHOW)` on Windows for reliable camera access.

2. **Add retry logic** for camera initialization.

3. **Ensure both caller and callee start video streaming** (verify the flow is correct).

4. **Add logging** throughout the dispatch and streaming paths.

---

### Component 4: UI

#### [MODIFY] [ui.py](file:///d:/chat-app/ui.py)

1. **Fix `VideoWindow`** to handle the case where the caller's video window must be created.

2. **Add local video preview** — show the user their own camera feed in the video window alongside the remote feed.

3. **Ensure video window is properly created on both sides** of the call.

---

## Detailed Implementation

### networking.py Changes

The key change is making the framing protocol **unambiguous**:

```python
# Frame types
FRAME_TEXT   = b'\x01'
FRAME_BINARY = b'\x02'

def send_frame(sock, payload):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    sock.sendall(FRAME_TEXT + struct.pack(">I", len(data)) + data)

def send_binary_frame(sock, meta, raw):
    meta["chunk_size"] = len(raw)
    header = json.dumps(meta, ensure_ascii=False).encode("utf-8")
    sock.sendall(FRAME_BINARY + struct.pack(">I", len(header)) + header 
                              + struct.pack(">I", len(raw)) + raw)

def recv_frame(sock):
    type_byte = _recv_exactly(sock, 1)
    if type_byte is None:
        return None
    raw_len = _recv_exactly(sock, 4)
    if raw_len is None:
        return None
    (length,) = struct.unpack(">I", raw_len)
    data = _recv_exactly(sock, length)
    if data is None:
        return None
    frame = json.loads(data.decode("utf-8"))
    
    if type_byte == FRAME_BINARY:
        raw_size_bytes = _recv_exactly(sock, 4)
        if raw_size_bytes is None:
            return None
        (raw_size,) = struct.unpack(">I", raw_size_bytes)
        frame["_raw"] = _recv_exactly(sock, raw_size)
    
    return frame
```

### server.py Changes

```python
# After creating Connection and registering user:
# Send user list DIRECTLY via send_frame to the raw socket first
# This guarantees the new client gets it even before recv-loop starts
conn = Connection(sock, ...)
session = ClientSession(username, conn)
self._clients[username] = session

# Send welcome with user list directly to new client
users = list(self._clients.keys())
conn.send({"type": "user_list", "users": users})

# Then broadcast to ALL other clients
self._broadcast_user_list()
```

### client_core.py Video Fix

```python
def _video_capture_loop(self):
    import cv2
    import platform
    
    # Use DirectShow backend on Windows for reliable camera access
    if platform.system() == "Windows":
        cap = cv2.VideoCapture(0, cv2.CAP_DSHOW)
    else:
        cap = cv2.VideoCapture(0)
    
    if not cap.isOpened():
        log.warning("Could not open webcam")
        return
    
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 320)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 240)
    cap.set(cv2.CAP_PROP_FPS, 15)
    
    log.info("Video capture started")
    while not self._stop_capture.is_set() and self.call.status == CallState.ACTIVE:
        ret, frame = cap.read()
        if not ret:
            time.sleep(0.01)
            continue  # retry instead of break
        jpeg = cv_frame_to_jpeg(frame, quality=40)
        if jpeg and self._conn and self.call.peer:
            self._conn.send_binary({
                "type": "video_chunk",
                "sender": self.username,
                "receiver": self.call.peer,
            }, jpeg)
        time.sleep(1 / 15)
    cap.release()
```

---

## Data Flow Diagrams

### Message Flow
```
Client A                    Server                     Client B
   │                          │                           │
   │─── send_frame(msg) ────►│                           │
   │    type: "message"       │                           │
   │    receiver: "B"         │                           │
   │                          │── _on_message() ──►       │
   │                          │   reads receiver="B"      │
   │                          │── _relay("B", frame) ───►│
   │                          │   send_frame to B         │
   │                          │                           │── _dispatch()
   │                          │                           │   on_message callback
```

### User List Sync Flow
```
Client B connects:
   Server:
     1. Authenticate B
     2. Create Connection for B
     3. Add B to self._clients
     4. Send user_list DIRECTLY to B (inside lock)
     5. Broadcast user_list to ALL clients (A and B)
   
   Result: Both A and B have complete, consistent user lists.
```

### Video Streaming Flow
```
Client A (caller)           Server                    Client B (callee)
   │                          │                           │
   │── call_request ────────►│── relay to B ────────────►│
   │                          │                           │── CallNotification shown
   │                          │                           │── User clicks Accept
   │◄── call_accept ─────────│◄── call_accept ───────────│
   │                          │                           │
   │── _start_streaming()    │                           │── _start_streaming()
   │   opens cv2.VideoCapture│                           │   opens cv2.VideoCapture
   │                          │                           │
   │── video_chunk ──────────►│                           │
   │   (binary frame)        │── relay raw to B ────────►│
   │                          │                           │── update_frame(jpeg)
   │                          │                           │
   │◄────────────────────────│◄── video_chunk ───────────│
   │   update_frame(jpeg)    │   (binary frame)          │
```

---

## Verification Plan

### Automated Tests
1. Run `python server.py` in one terminal
2. Run `python client.py` in two separate terminals
3. Register/login two users
4. Verify both user lists show each other
5. Send messages bidirectionally
6. Initiate a video call and verify camera opens

### Manual Testing Script
```bash
# Terminal 1: Start server
python server.py --port 9000

# Terminal 2: Client A
python client.py

# Terminal 3: Client B  
python client.py
```

**Test cases:**
- [ ] Both clients see each other in the user list after connecting
- [ ] Messages from A→B appear on B's screen
- [ ] Messages from B→A appear on A's screen
- [ ] Video call: camera opens on both sides
- [ ] Video call: frames are visible in the VideoWindow
- [ ] Disconnect: user list updates when a client disconnects

---

## Open Questions

> [!IMPORTANT]
> **Camera index**: The code uses `cv2.VideoCapture(0)` which assumes the default camera. If you have multiple cameras, would you like to add a camera selection UI?

> [!NOTE]
> **Audio calls**: The audio streaming code depends on PyAudio which requires system-level portaudio libraries. If you don't have PyAudio installed, audio calls will be disabled but video and messaging will still work. Is PyAudio installed on your system?
