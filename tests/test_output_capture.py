from __future__ import annotations

import io
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from dcp.core.cas import ContentStore
from dcp.core.contracts import CheckCommand
from dcp.executors import _output
from dcp.executors.docker_host import DockerHostExecutor
from dcp.executors.local_sandbox import LocalSandboxExecutor
from dcp.executors.workspace import WorkspaceManager


def test_concurrent_fsync_and_sweep(tmp_path, monkeypatch):
    store = ContentStore(tmp_path)
    collector = ContentStore(tmp_path)
    ready = threading.Barrier(3)
    release = threading.Event()
    fsync = os.fsync

    def paused_fsync(fd):
        fsync(fd)
        os.utime(fd, (1, 1))
        ready.wait(timeout=5)
        assert release.wait(10)

    monkeypatch.setattr(os, "fsync", paused_fsync)
    orphan = store.tmp_dir / ".put-orphan"
    orphan.touch()
    os.utime(orphan, (1, 1))
    payload = b"stdout" * 25059
    with ThreadPoolExecutor(2) as workers:
        # Different envelopes for the same digest must agree on the published object.
        writes = [workers.submit(store.put_bytes, payload, media_type=media)
                  for media in ("text/plain", "application/zip")]
        try:
            ready.wait(timeout=5)
            collector.sweep(max_total_bytes=0)
            assert not orphan.exists()
            assert len(list(store.tmp_dir.iterdir())) == 2
        finally:
            release.set()
        first, second = [write.result() for write in writes]

    assert first.compressed == second.compressed
    assert first.stored_bytes == second.stored_bytes
    assert collector.sweep(max_total_bytes=0)["removed_objects"] == 0
    assert store.get_bytes(first.sha256) == payload
    assert not list(store.tmp_dir.iterdir())


@pytest.mark.parametrize("backend", ["docker", "local"])
def test_slow_failed_stdout_is_preserved(tmp_path, monkeypatch, backend):
    cas = ContentStore(tmp_path / "cas")
    ws = WorkspaceManager(tmp_path / "work")
    put_bytes = cas.put_bytes
    delay = 5.5

    def slow_put(data, **kwargs):
        if len(data) == 150352:
            time.sleep(delay)
        return put_bytes(data, **kwargs)

    monkeypatch.setattr(cas, "put_bytes", slow_put)
    cmd = CheckCommand("fail", (sys.executable, "-c",
                       "import sys; sys.stdout.buffer.write(b'x'*150352); sys.exit(1)"))
    started = time.monotonic()
    if backend == "docker":
        executor = DockerHostExecutor(ws, cas)
        monkeypatch.setattr(executor, "build_docker_argv", lambda **kw: list(cmd.argv))
        monkeypatch.setattr(executor, "_inspect_oom_killed", lambda *_: False)
        monkeypatch.setattr(executor, "_remove_container_verified", lambda *_: True)
        step, _ = executor._run_one("run", 0, cmd, default_image=executor.default_image,
                                    source_dir=tmp_path, shared_cache_dir=None, cancel_event=None)
    else:
        step, _ = LocalSandboxExecutor(ws, cas)._run_one(
            cmd, source_dir=tmp_path, base_env={}, cancel_event=None
        )
    assert step.exit_code == 1
    assert not step.truncated
    assert cas.get_bytes(step.stdout_cas_sha256) == b"x" * 150352
    assert step.stderr_cas_sha256 is None
    assert time.monotonic() - started - step.duration_seconds > 5


@pytest.mark.parametrize("timeout", [False, True])
def test_capture_diagnostic_survives_long_stderr(tmp_path, monkeypatch, timeout):
    cas = ContentStore(tmp_path)
    stdout = io.BytesIO(b"failed")
    stderr = io.BytesIO(b"e" * 2400)
    release = threading.Event()
    completed = threading.Event()
    put_stream = cas.put_stream

    def capture(stream, **kwargs):
        if stream is stdout:
            if timeout:
                release.wait(5)
                completed.set()
            raise OSError("disk failure")
        return put_stream(stream, **kwargs)

    monkeypatch.setattr(cas, "put_stream", capture)
    monkeypatch.setattr(_output, "_DRAIN_TIMEOUT", 0.2)
    output = _output.ProcessOutput(cas, SimpleNamespace(stdout=stdout, stderr=stderr))
    try:
        out, err, truncated, tail = output.finish()
        assert truncated and out is None and err is not None
        assert "stdout capture" in tail
        assert "e\n[DCP stdout capture" in tail
        assert ("timed out" if timeout else "OSError: disk failure") in tail
    finally:
        release.set()
        if timeout:
            assert completed.wait(2)


@pytest.mark.parametrize("cancelled", [False, True])
def test_docker_stop_removes_container_before_drain(tmp_path, monkeypatch, cancelled):
    cas = ContentStore(tmp_path / "cas")
    executor = DockerHostExecutor(WorkspaceManager(tmp_path / "work"), cas)
    cmd = CheckCommand("stop", ("sleep", "60"), timeout_seconds=60 if cancelled else 0)
    cancel_event = threading.Event()
    removed = threading.Event()
    events = []

    class DockerProcess:
        stdout = io.BytesIO(b"partial log")
        stderr = io.BytesIO()

        def poll(self):
            if cancelled:
                cancel_event.set()
            return None

        def kill(self):
            events.append("cli killed")

        def wait(self, timeout):
            events.append("cli reaped")
            return -9

    def docker_run(argv, **kwargs):
        events.append(argv[1])
        if argv[1] == "rm":
            assert argv[2] == "-f"
            removed.set()
        return SimpleNamespace(returncode=0, stdout="false", stderr="")

    put_stream = cas.put_stream

    def capture(stream, **kwargs):
        assert removed.wait(3), "container still holds the pipe open"
        return put_stream(stream, **kwargs)

    monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: DockerProcess())
    monkeypatch.setattr("subprocess.run", docker_run)
    monkeypatch.setattr(cas, "put_stream", capture)
    step, _ = executor._run_one("run", 0, cmd, default_image=executor.default_image,
                                source_dir=tmp_path, shared_cache_dir=None, cancel_event=cancel_event)
    assert events == ["kill", "cli killed", "cli reaped", "inspect", "rm"]
    assert step.cancelled is cancelled and step.timed_out is not cancelled
    assert cas.get_bytes(step.stdout_cas_sha256) == b"partial log"
