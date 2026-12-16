"""One monotonic shutdown budget for admission, cooperative cancellation and drain."""
from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from concurrent.futures import Future
from collections.abc import Callable, Iterator


class ShutdownController:
    def __init__(self) -> None:
        self.stopping = threading.Event()
        self._changed = threading.Condition()
        self._cancel_events: set[threading.Event] = set()
        self._active = 0
        self._deadline = None
        self._drain_deadline = None

    def admit(self) -> bool:
        """Register work before handing it to another thread."""
        with self._changed:
            if self.stopping.is_set():
                return False
            self._active += 1
            return True

    def finished(self) -> None:
        with self._changed:
            self._active -= 1
            self._changed.notify_all()

    def start_background(self, name: str, action: Callable[[], None]) -> bool:
        if not self.admit():
            return False

        def run():
            try:
                action()
            finally:
                self.finished()

        try:
            threading.Thread(name=name, target=run, daemon=True).start()
        except BaseException:
            self.finished()
            raise
        return True

    def run_until_stopped(self, name, action, *, cleanup=None):
        """Run a single-shot command or polling loop while its signal-handling thread can drain."""
        result = Future()

        def run():
            try:
                result.set_result(action())
            except BaseException as exc:
                result.set_exception(exc)
            finally:
                self.begin()
                if cleanup:
                    cleanup()

        if not self.start_background(name, run):
            return None
        self.stopping.wait()
        self.wait()
        return result.result() if result.done() else None

    @contextmanager
    def cancellation(self, event: threading.Event | None = None, *, cancel_on_stop: bool = True) -> Iterator[threading.Event]:
        event = event or threading.Event()
        with self._changed:
            self._active += 1
            if cancel_on_stop:
                self._cancel_events.add(event)
                if self.stopping.is_set():
                    event.set()
        try:
            yield event
        finally:
            with self._changed:
                if cancel_on_stop:
                    self._cancel_events.discard(event)
            self.finished()

    def begin(self, timeout: float = 10.0) -> float:
        with self._changed:
            if self._deadline is not None:
                return self._deadline
            budget = max(0.0, timeout)
            self._deadline = time.monotonic() + budget
            self._drain_deadline = self._deadline - min(2.0, budget * 0.25)
            self.stopping.set()
            events = tuple(self._cancel_events)
        for event in events:
            event.set()
        return self._deadline

    def remaining(self, *, drain=False) -> float | None:
        deadline = self._drain_deadline if drain else self._deadline
        return None if deadline is None else max(0.0, deadline - time.monotonic())

    def wait(self, timeout=None) -> bool:
        with self._changed:
            if timeout is None:
                timeout = self.remaining(drain=True)
            return self._changed.wait_for(lambda: self._active == 0, timeout=timeout)

    def finish_within_deadline(self, name, action):
        """OS and SQLite cleanup may block. Never extend the caller's drain budget."""
        thread = threading.Thread(name=name, target=action, daemon=True)
        thread.start()
        thread.join(self.remaining())
        if thread.is_alive():
            logging.getLogger(__name__).warning("shutdown deadline reached during %s", name)

    def shutdown(self, app, *, pool=None, server=None, timeout=10.0):
        self.begin(timeout)
        try:
            if server is not None:
                server.stop_accepting(self.remaining(drain=True))
                server.server_close()
            self.drain(app, pool)
        finally:
            try:
                self.finish_within_deadline("warm-pool-cleanup", app.workspaces.close)
            finally:
                app.db.close()

    def drain(self, app, pool):
        app.shadow_reviews.stop(timeout=0)
        if pool is not None:
            pool.join(self.remaining(drain=True))
        app.shadow_reviews.stop(timeout=self.remaining(drain=True))
        if not self.wait():
            logging.getLogger(__name__).warning("shutdown deadline reached with active requests or background tasks")
