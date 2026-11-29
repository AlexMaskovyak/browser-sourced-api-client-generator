"""Pause the consumer's first Python connection to the disposable HTTPS backend."""

import os
import sys
import time
from pathlib import Path

barrier = Path(os.environ["HANDOFF_TEST_BARRIER"])
backend_port = int(os.environ["HANDOFF_TEST_BACKEND_PORT"])
connecting = barrier / "connecting"
resume = barrier / "resume"


def pause_python_backend_connection(event, arguments):
    """Allow browser debugging traffic and pause Python just before its backend TCP connect."""
    if event != "socket.connect" or arguments[1] != ("127.0.0.1", backend_port):
        return
    with connecting.open("a") as connections:
        connections.write("connect\n")
    deadline = time.monotonic() + 30
    while not resume.is_file():
        if time.monotonic() >= deadline:
            raise TimeoutError("The test did not release the Python backend connection.")
        time.sleep(0.02)


sys.addaudithook(pause_python_backend_connection)
