"""
client.py — Entry point for the PyChatX desktop client.

Usage:
    python client.py [--host 127.0.0.1] [--port 9000]

The login screen lets you override host/port before connecting.
"""

import sys
import os

# Make sure local modules resolve correctly
sys.path.insert(0, os.path.dirname(__file__))

from ui import main

if __name__ == "__main__":
    main()
