"""
server.py — Multi-client chat server.

Architecture
────────────
• One thread per connected client (recv loop inside Connection).
• Main thread only: accept() loop.
• Thread-safe user registry protects the clients dict.
• Routing: server reads frame["receiver"] and forwards to the right client.
• Media streaming (audio/video): server relays raw chunks, never decodes them.

Run:
    python server.py [--host 0.0.0.0] [--port 9000]
"""

import argparse
import json
import logging
import socket
import threading
import time
from typing import Dict, Optional

from networking import Connection, send_frame

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [SERVER] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("server")

HOST = "0.0.0.0"
PORT = 9000


class ClientSession:
    def __init__(self, username: str, conn: Connection):
        self.username = username
        self.conn = conn
        self.joined_at = time.time()
        self.in_call_with: Optional[str] = None  # peer username during call


class ChatServer:
    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port
        self._clients: Dict[str, ClientSession] = {}  # username → session
        self._lock = threading.Lock()
        self._credentials: Dict[str, str] = {}        # username → password (in-memory demo)

    # ── lifecycle ───────────────────────────────────────────────────────

    def start(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.host, self.port))
        srv.listen(50)
        log.info("Listening on %s:%d", self.host, self.port)
        try:
            while True:
                sock, addr = srv.accept()
                log.info("New TCP connection from %s", addr)
                threading.Thread(
                    target=self._handshake, args=(sock, addr), daemon=True
                ).start()
        except KeyboardInterrupt:
            log.info("Shutting down")
        finally:
            srv.close()

    # ── handshake ───────────────────────────────────────────────────────

    def _handshake(self, sock: socket.socket, addr):
        """
        Exchange login/register frames before creating a full Connection.
        We do this synchronously to keep auth outside the recv-loop.
        """
        sock.settimeout(30)
        try:
            from networking import recv_frame
            frame = recv_frame(sock)
            if not frame:
                sock.close()
                return

            action = frame.get("type")          # "login" or "register"
            username = (frame.get("username") or "").strip()
            password = frame.get("password", "")

            if not username or not password:
                send_frame(sock, {"type": "auth_response", "ok": False,
                                  "error": "Username and password required."})
                sock.close()
                return

            with self._lock:
                if action == "register":
                    if username in self._credentials:
                        send_frame(sock, {"type": "auth_response", "ok": False,
                                          "error": "Username already taken."})
                        sock.close()
                        return
                    self._credentials[username] = password
                    log.info("Registered: %s", username)

                elif action == "login":
                    stored = self._credentials.get(username)
                    if stored is None or stored != password:
                        send_frame(sock, {"type": "auth_response", "ok": False,
                                          "error": "Invalid credentials."})
                        sock.close()
                        return

                else:
                    send_frame(sock, {"type": "auth_response", "ok": False,
                                      "error": "Unknown action."})
                    sock.close()
                    return

                # Kick old connection if same user reconnects
                if username in self._clients:
                    log.info("Kicking old session for %s", username)
                    old = self._clients.pop(username)
                    old.conn.close()

                # Send auth success BEFORE creating Connection
                # (Connection starts a recv-loop thread that would consume
                # anything on the socket, so auth_response must go first)
                send_frame(sock, {"type": "auth_response", "ok": True})
                sock.settimeout(None)

                conn = Connection(
                    sock,
                    on_message=lambda f, u=username: self._on_message(u, f),
                    on_disconnect=lambda u=username: self._on_disconnect(u),
                    label=username,
                )
                session = ClientSession(username, conn)
                self._clients[username] = session
                log.info("User online: %s  (total=%d)", username, len(self._clients))

                # ─── FIX: Send the user list directly to the new client ───
                # This eliminates the race condition where the recv-loop hasn't
                # started yet when the broadcast fires.  We build the list while
                # still holding the lock, and send it directly via conn.send().
                # conn.send() uses its own send_lock, so it's safe.
                users = list(self._clients.keys())

            # Send user list directly to the newly joined client.
            # This is safe even if the recv-loop hasn't started — we're writing
            # to the socket, not reading from it.
            conn.send({"type": "user_list", "users": users})
            log.debug("Sent direct user_list to %s: %s", username, users)

            # Now broadcast the updated user list to ALL clients (including
            # the new one — receiving it twice is harmless and guarantees
            # consistency).
            self._broadcast_user_list()

        except Exception as e:
            log.warning("Handshake error from %s: %s", addr, e)
            try:
                sock.close()
            except Exception:
                pass

    # ── message routing ─────────────────────────────────────────────────

    def _on_message(self, sender: str, frame: dict):
        msg_type = frame.get("type", "")
        receiver = frame.get("receiver", "")
        frame["sender"] = sender  # always stamp sender server-side

        log.debug("[%s → %s] type=%s", sender, receiver, msg_type)

        # ── call signalling ──────────────────────────────────────────────
        if msg_type == "call_request":
            self._relay(receiver, frame)

        elif msg_type == "call_accept":
            with self._lock:
                s = self._clients.get(sender)
                r = self._clients.get(receiver)
                if s and r:
                    s.in_call_with = receiver
                    r.in_call_with = sender
            self._relay(receiver, frame)

        elif msg_type == "call_reject":
            self._relay(receiver, frame)

        elif msg_type == "call_end":
            with self._lock:
                for uname in (sender, receiver):
                    s = self._clients.get(uname)
                    if s:
                        s.in_call_with = None
            self._relay(receiver, frame)

        # ── media streaming (relay raw chunks) ───────────────────────────
        elif msg_type in ("audio_chunk", "video_chunk"):
            raw = frame.pop("_raw", None)
            if raw and receiver:
                with self._lock:
                    target = self._clients.get(receiver)
                if target:
                    log.debug("Relaying %s from %s to %s (%d bytes)",
                              msg_type, sender, receiver, len(raw))
                    target.conn.send_binary(frame, raw)
                else:
                    log.debug("Relay %s failed: %s not online", msg_type, receiver)

        # ── file transfer ────────────────────────────────────────────────
        elif msg_type in ("file_meta", "file_chunk", "file_end"):
            raw = frame.pop("_raw", None)
            if raw is not None:
                with self._lock:
                    target = self._clients.get(receiver)
                if target:
                    target.conn.send_binary(frame, raw)
            else:
                self._relay(receiver, frame)

        # ── regular chat / voice notes ────────────────────────────────────
        else:
            self._relay(receiver, frame)

    def _relay(self, receiver: str, frame: dict):
        with self._lock:
            target = self._clients.get(receiver)
        if target:
            log.debug("Relaying frame type=%s to %s", frame.get("type"), receiver)
            target.conn.send(frame)
        else:
            log.debug("Relay failed: %s not online", receiver)

    # ── disconnect ──────────────────────────────────────────────────────

    def _on_disconnect(self, username: str):
        with self._lock:
            self._clients.pop(username, None)
        log.info("User offline: %s  (total=%d)", username, len(self._clients))
        self._broadcast_user_list()

    # ── broadcasts ──────────────────────────────────────────────────────

    def _broadcast_user_list(self):
        with self._lock:
            users = list(self._clients.keys())
            targets = list(self._clients.values())
        frame = {"type": "user_list", "users": users}
        log.info("Broadcasting user_list: %s to %d clients", users, len(targets))
        for session in targets:
            session.conn.send(frame)


# ────────────────────────────────── entry ──────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Chat Server")
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args()
    ChatServer(args.host, args.port).start()


if __name__ == "__main__":
    main()
