"""Pull-based cross-host `dcp runner` client (connects runner hosts to central Core).

Architecture:
- Core stays lightweight (can live anywhere) and never needs inbound SSH tunnels to runners.
- Any execution host runs `dcp runner --core-url ... --token-env ...`, polling `/v1/runners/claim`,
  maintaining automatic `/v1/runners/heartbeat` lease renewals, running commands in LocalSandbox
  or DockerHost, and reporting structured outcomes back to `/v1/runners/report`.
"""

from __future__ import annotations

import fcntl
import json
import logging
import threading
import time
import urllib.request
from contextvars import copy_context
from pathlib import Path
from typing import Any

from ..core.cas import ContentStore
from ..core.correlation import request_id
from ..core.contracts import RunSpec
from ..core.errors import ValidationError
from ..pipeline.verify_dispatch import dispatch_run_spec, operation_outcome
from .lifecycle import ShutdownController
from ..executors import DockerHostExecutor, LocalSandboxExecutor, WorkspaceManager

RUNNER_SUPPORTED_EXECUTORS: tuple[str, ...] = ("local_sandbox", "docker_host")

_RUNNER_SWEEP_INTERVAL = 60.0
_RUNNER_CAS_MAX_AGE = 7 * 86400
_RUNNER_SWEEP_ENTRIES = 2048


class CoreHttpClient:
    """Minimal authenticated JSON HTTP client for both `dcp runner` and remote `dcp` CLI."""

    def __init__(self, base_url: str, *, token: str | None = None, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def request(
        self, method: str, path: str, payload: dict[str, Any] | None = None, *, timeout: float | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        data = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {"Accept": "application/json"}
        if rid := request_id.get():
            headers["X-Request-ID"] = rid
        if data is not None or method not in ("GET", "HEAD", "OPTIONS"):
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=self.timeout if timeout is None else timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))


class PullRunner:
    """Polls a central DCP Core for verify work, runs locally/in Docker, and reports results."""

    def __init__(
        self,
        client: CoreHttpClient,
        *,
        runner_id: str,
        workspace_root: Path,
        repo_overrides: dict[str, str] | None = None,
        capacity_gate=None,
        lifecycle=None,
        lease_seconds: float = 120.0,
        supported_executors: tuple[str, ...] | list[str] | set[str] | None = None,
    ) -> None:
        self.capacity_gate = capacity_gate
        self.lifecycle = lifecycle or ShutdownController()
        self.client = client
        self.runner_id = runner_id
        self.workspaces = WorkspaceManager(workspace_root)
        self.cas = ContentStore(workspace_root / "runner-cas")
        self._next_sweep = 0.0
        self.local_exec = LocalSandboxExecutor(self.workspaces, self.cas)
        self.docker_exec = DockerHostExecutor(self.workspaces, self.cas)
        self.repo_overrides = dict(repo_overrides or {})
        self.lease_seconds = lease_seconds
        raw_execs = RUNNER_SUPPORTED_EXECUTORS if supported_executors is None else supported_executors
        execs = tuple(dict.fromkeys(str(e).strip() for e in raw_execs if str(e).strip()))
        invalid = [e for e in execs if e not in RUNNER_SUPPORTED_EXECUTORS]
        if invalid:
            raise ValidationError(f"unsupported PullRunner executors: {invalid}")
        if not execs:
            raise ValidationError("supported_executors must be non-empty")
        self.supported_executors: tuple[str, ...] = execs

    def run(self, *, project_id=None, once=False, poll_seconds=1.0):
        """Bound shutdown even if a remote claim/report is waiting on the network."""
        def poll():
            processed = False
            while not self.lifecycle.stopping.is_set():
                processed = self.poll_once(project_id=project_id)
                if once:
                    break
                if not processed:
                    self.lifecycle.stopping.wait(poll_seconds)
            return processed

        return self.lifecycle.run_until_stopped("pull-runner", poll, cleanup=self.workspaces.close)

    def poll_once(self, *, project_id: str | None = None) -> bool:
        if self.lifecycle.stopping.is_set():
            return False
        # Runners can share a workspace root. Hold a shared lock from claim
        # through report, so even a job longer than the grace period stays safe.
        with (self.cas.root / ".runner-active.lock").open("a+b") as active:
            now = time.monotonic()
            if now >= self._next_sweep:
                self._next_sweep = now + _RUNNER_SWEEP_INTERVAL
                try:
                    fcntl.flock(active, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    try:
                        self.cas.sweep_expired_batch(max_age_seconds=_RUNNER_CAS_MAX_AGE,
                                                     max_entries=_RUNNER_SWEEP_ENTRIES)
                    except Exception:
                        logging.getLogger(__name__).warning("runner CAS cleanup failed", exc_info=True)
            fcntl.flock(active, fcntl.LOCK_SH)
            with self.lifecycle.cancellation() as cancel_event:
                return False if cancel_event.is_set() else self._claim_and_execute(project_id, cancel_event)

    def _claim_and_execute(self, project_id: str | None, cancel_evt) -> bool:
        body: dict[str, Any] = {
            "runner_id": self.runner_id,
            "lease_seconds": self.lease_seconds,
            "kinds": ["verify"],
            "supported_executors": list(self.supported_executors),
        }
        if project_id:
            body["project_id"] = project_id
        resp = self.client.request("POST", "/v1/runners/claim", body)
        work = resp.get("work")
        if not work:
            return False

        op = work["operation"]
        rid = (op.get("authority") or {}).get("request_id") or op["operation_id"]
        token = request_id.set(rid)
        try:
            return self._execute_and_report(work, cancel_evt)
        finally:
            request_id.reset(token)

    def _execute_and_report(self, work, cancel_evt):
        op = work["operation"]
        claim_token = work["claim_token"]
        pid = op["project_id"]
        op_id = op["operation_id"]
        spec_dict = work["run_spec"]

        repo_path = self.repo_overrides.get(pid) or (
            work["project"].get("config", {}).get("verify", {}).get("repo_path")
        )
        spec_payload = {"project_id": pid, "aggregate_key": op["aggregate_key"], **spec_dict}
        run_spec = RunSpec.from_dict(spec_payload, source_repo_path=repo_path)

        hb_stop = threading.Event()

        def _hb() -> None:
            while not hb_stop.wait(max(0.5, self.lease_seconds / 3.0)):
                try:
                    hb = self.client.request(
                        "POST",
                        "/v1/runners/heartbeat",
                        {
                            "project_id": pid,
                            "operation_id": op_id,
                            "claim_token": claim_token,
                            "lease_seconds": self.lease_seconds,
                        },
                    )
                    if hb.get("cancel_requested"):
                        cancel_evt.set()
                except Exception:
                    cancel_evt.set()
                    return

        t = threading.Thread(target=copy_context().run, args=(_hb,), daemon=True)
        t.start()
        try:
            executors = {"local_sandbox": self.local_exec, "docker_host": self.docker_exec}
            res = dispatch_run_spec(
                op_id, run_spec, executors={k: executors[k] for k in self.supported_executors},
                cancel_event=cancel_evt, capacity_gate=self.capacity_gate,
            )
            outcome, err = operation_outcome(res, cancel_evt)
            fields = {"operation_id": op_id, "request_id": request_id.get(), "outcome": outcome, "project_id": pid}
            logging.getLogger(__name__).info("runner verification %s", json.dumps(fields), extra=fields)

            self.client.request(
                "POST",
                "/v1/runners/report",
                {
                    "project_id": pid,
                    "operation_id": op_id,
                    "claim_token": claim_token,
                    "outcome": outcome,
                    "commit_sha": run_spec.commit_sha,
                    "plan_digest": run_spec.plan_digest,
                    "result": res.to_dict(),
                    "error": err,
                },
            )
        finally:
            hb_stop.set()
            t.join(timeout=2.0)
        return True
