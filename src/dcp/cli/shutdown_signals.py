"""Deliver process shutdown signals to a thread outside the signal handler."""
from __future__ import annotations

import os
import signal
import threading
from contextlib import contextmanager


@contextmanager
def shutdown_signals(lifecycle, *, server=None):
    reader, writer = os.pipe()
    os.set_blocking(writer, False)

    def request_stop(_signum, _frame):
        try:
            os.write(writer, b"x")
        except BlockingIOError:
            pass  # A shutdown request is already pending.

    def watch():
        if os.read(reader, 1):
            lifecycle.begin()
            if server is not None:
                server.stop_accepting()

    watcher = threading.Thread(target=watch, name="dcp-shutdown-signal")
    watcher.start()
    previous = {}
    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous[signum] = signal.signal(signum, request_stop)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        os.close(writer)
        watcher.join()
        os.close(reader)
