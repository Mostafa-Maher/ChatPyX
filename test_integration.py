"""
Quick integration test: starts two clients, verifies user list sync and messaging.
Run AFTER starting the server on port 9000.
"""
import sys
import os
import time
import threading

sys.path.insert(0, os.path.dirname(__file__))

from client_core import ChatClient

results = {"user_list_a": None, "user_list_b": None, "msg_received": None}
events = {
    "user_list_a": threading.Event(),
    "user_list_b": threading.Event(),
    "msg_b": threading.Event(),
}


def test():
    # Client A: register + connect
    client_a = ChatClient("127.0.0.1", 9000)
    ok, err = client_a.connect("alice", "pass123", "register")
    assert ok, f"Client A register failed: {err}"
    print("[OK] Client A registered and connected as 'alice'")

    def on_user_list_a(users):
        results["user_list_a"] = users
        events["user_list_a"].set()

    client_a.on_user_list = on_user_list_a

    # Client B: register + connect
    client_b = ChatClient("127.0.0.1", 9000)
    ok, err = client_b.connect("bob", "pass456", "register")
    assert ok, f"Client B register failed: {err}"
    print("[OK] Client B registered and connected as 'bob'")

    def on_user_list_b(users):
        results["user_list_b"] = users
        events["user_list_b"].set()

    def on_msg_b(sender, text, ts):
        results["msg_received"] = (sender, text)
        events["msg_b"].set()

    client_b.on_user_list = on_user_list_b
    client_b.on_message = on_msg_b

    # Wait for both to receive user lists
    events["user_list_a"].wait(timeout=5)
    events["user_list_b"].wait(timeout=5)

    print(f"  Client A sees users: {results['user_list_a']}")
    print(f"  Client B sees users: {results['user_list_b']}")

    # Verify user list sync (both should see each other)
    assert results["user_list_a"] is not None, "Client A never got user list!"
    assert "bob" in results["user_list_a"], f"Client A doesn't see bob! Got: {results['user_list_a']}"
    print("[OK] Client A sees 'bob' in user list")

    assert results["user_list_b"] is not None, "Client B never got user list!"
    assert "alice" in results["user_list_b"], f"Client B doesn't see alice! Got: {results['user_list_b']}"
    print("[OK] Client B sees 'alice' in user list  (BUG #2 FIXED)")

    # Test messaging: A sends to B
    client_a.send_message("bob", "Hello from Alice!")
    events["msg_b"].wait(timeout=5)

    assert results["msg_received"] is not None, "Client B never received message!"
    sender, text = results["msg_received"]
    assert sender == "alice", f"Wrong sender: {sender}"
    assert text == "Hello from Alice!", f"Wrong text: {text}"
    print(f"[OK] Client B received message: '{text}' from '{sender}'  (BUG #1 FIXED)")

    # Clean up
    client_a.disconnect()
    client_b.disconnect()
    time.sleep(0.5)
    print("\n=== ALL TESTS PASSED ===")


if __name__ == "__main__":
    test()
