"""Capture both process streams concurrently and bound the wait after process cleanup."""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from typing import IO

from ..core.cas import CasRef, ContentStore, PublicationPinError

_LOG = logging.getLogger(__name__)
_DRAIN_TIMEOUT = 60.0


class ProcessOutput:
    def __init__(self, cas: ContentStore, proc: subprocess.Popen[bytes]) -> None:
        self._results: dict[str, tuple[CasRef | None, bool, str]] = {}
        self._errors: dict[str, str] = {}
        self._pin_failure: str | None = None
        self._threads: dict[str, threading.Thread] = {}
        for name, stream in (("stdout", proc.stdout), ("stderr", proc.stderr)):
            assert stream is not None
            thread = threading.Thread(target=self._drain, args=(cas, name, stream), daemon=True)
            self._threads[name] = thread
            thread.start()

    def _drain(self, cas: ContentStore, name: str, stream: IO[bytes]) -> None:
        try:
            with stream:
                self._results[name] = cas.put_stream(stream, strategy="head_tail")
        except PublicationPinError as exc:
            self._pin_failure = str(exc)
        except Exception as exc:
            _LOG.exception("Failed to capture %s", name)
            self._errors[name] = f"[DCP {name} capture failed: {type(exc).__name__}: {str(exc)[:300]}]"

    def finish(self) -> tuple[CasRef | None, CasRef | None, bool, str]:
        deadline = time.monotonic() + _DRAIN_TIMEOUT
        diagnostics = []
        tails = []
        truncated = False
        refs = {}
        for name, thread in self._threads.items():
            thread.join(max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                message = f"[DCP {name} capture timed out after {_DRAIN_TIMEOUT:g}s]"
                _LOG.warning(message)
                diagnostics.append(message)
                continue
            if name in self._errors:
                diagnostics.append(self._errors[name])
            if name in self._results:
                ref, cut, tail = self._results[name]
                refs[name] = ref
                truncated |= cut
                if tail:
                    tails.append(tail)
        if self._pin_failure is not None:
            raise PublicationPinError(self._pin_failure)
        excerpt = "\n".join(tails + diagnostics)[-1200:]
        return refs.get("stdout"), refs.get("stderr"), truncated or bool(diagnostics), excerpt
