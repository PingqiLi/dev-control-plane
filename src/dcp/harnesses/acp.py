"""One ACP v1 turn per isolated stdio process (newline-delimited JSON-RPC 2.0)."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import time
from collections import deque
from contextlib import suppress
from dataclasses import asdict

from ..core.errors import ValidationError
from ..core.harness_policy import SESSION_ADDRESS
from .commands import BASE_ENV, command_parts
from .headless import _build_sanitized_env, extract_structured_json_for_schema
from .permissions import ACPDecision, ACPPermissionEvaluator, DEFAULT_MAX_PERMISSION, resolve_permission
from .protocol import CAP_EXTERNAL_QUEUE, WakeAttemptResult, format_fixed_wake_prompt

_MAX_BYTES = 8 * 1024 * 1024
_GRACE = 0.25


class _Cancelled(Exception):
    pass


class _Rejected(ValueError):
    """The agent rejected the request before running it."""


def _permission(params, session, evaluator):
    """Grant only a single use for this prompt and audit the actual wire outcome."""
    cancelled = {"outcome": {"outcome": "cancelled"}}
    invalid = ACPDecision("unknown", "deny", "invalid_permission_request")
    if not isinstance(params, dict) or not session or params.get("sessionId") != session:
        return cancelled, invalid
    tool = params.get("toolCall")
    options = params.get("options")
    if not isinstance(tool, dict) or not isinstance(options, list):
        return cancelled, invalid
    decision = evaluator.evaluate(tool)
    wanted = "allow_once" if decision.decision == "allow" else "reject_once"
    seen = set()
    selected = None
    for option in options:
        key = option.get("optionId") if isinstance(option, dict) else None
        if not isinstance(key, str) or not key or key in seen:
            return cancelled, ACPDecision(decision.tool_kind, "deny", "invalid_permission_options")
        seen.add(key)
        if option.get("kind") == wanted:
            selected = key
    if selected is None:
        if decision.decision == "allow":
            decision = ACPDecision(decision.tool_kind, "deny", "no_single_use_option")
        return cancelled, decision
    return {"outcome": {"outcome": "selected", "optionId": selected}}, decision


def _reap(proc):
    # Closing stdin lets a cooperative server flush and exit with its real status.
    with suppress(OSError):
        proc.stdin.close()
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=_GRACE)
    leader_already_exited = proc.poll() is not None
    sent_signals: set[int] = set()
    # The leader may already have exited, leaving helpers in its process group.
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        if not leader_already_exited:
            sent_signals.add(-int(signal.SIGTERM))
    except (ProcessLookupError, PermissionError):
        return proc.wait()
    deadline = time.monotonic() + _GRACE
    while time.monotonic() < deadline:
        proc.poll()
        try:
            os.killpg(proc.pid, 0)
        except (ProcessLookupError, PermissionError):
            break
        time.sleep(0.01)
    else:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
            if not leader_already_exited:
                sent_signals.add(-int(signal.SIGKILL))
    proc.wait()
    return 0 if (not leader_already_exited and proc.returncode in sent_signals) else proc.returncode


class _Client:
    def __init__(self, evaluator, timeout, cancel_event=None):
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout_sec must be positive and finite")
        self.deadline = time.monotonic() + timeout
        self.cancel_event = cancel_event
        self.evaluator = evaluator
        self.mode = evaluator.permission
        self.decisions = deque(maxlen=128)
        self.pending = bytearray()
        self.received = 0
        self.request_id = 0
        self.session = None
        self.prompt_sent = False
        self.chunks = []
        self.returncode = None

    def _remaining(self):
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise _Cancelled
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("ACP timeout")
        return min(remaining, 0.1) if self.cancel_event is not None else remaining

    def _send(self, **message):
        data = memoryview((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
        stream = self.proc.stdin
        while data:
            _, ready, _ = select.select([], [stream], [], self._remaining())
            if ready:
                with suppress(BlockingIOError):
                    data = data[os.write(stream.fileno(), data):]

    def _receive(self):
        stream = self.proc.stdout
        while True:
            remaining = self._remaining()
            end = self.pending.find(b"\n")
            if end >= 0:
                line = self.pending[:end]
                del self.pending[:end + 1]
                try:
                    message = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError) as exc:
                    raise ValueError("Malformed ACP JSON") from exc
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    raise ValueError("Invalid ACP JSON-RPC message")
                return message
            ready, _, _ = select.select([stream], [], [], remaining)
            if ready:
                try:
                    chunk = os.read(stream.fileno(), 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    raise EOFError("ACP connection closed before response")
                self.received += len(chunk)
                if self.received > _MAX_BYTES:
                    raise ValueError("ACP response exceeds 8 MiB")
                self.pending.extend(chunk)

    def _callback(self, message):
        method = message["method"]
        params = message.get("params")
        if "id" in message:
            if method == "session/request_permission":
                session = self.session if self.prompt_sent else None
                reply, decision = _permission(params, session, self.evaluator)
                self.decisions.append(asdict(decision))
                self._send(id=message["id"], result=reply)
            else:
                self._send(id=message["id"], error={"code": -32601, "message": "Method not found"})
        elif method == "session/update" and self.prompt_sent and isinstance(params, dict):
            # session/load replays history. Never use that as output or wake evidence.
            if params.get("sessionId") != self.session:
                return
            update = params.get("update")
            if isinstance(update, dict) and update.get("sessionUpdate") == "agent_message_chunk":
                block = update.get("content")
                if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                    self.chunks.append(block["text"])

    def _request(self, method, **params):
        self.request_id += 1
        self._send(id=self.request_id, method=method, params=params)
        if method == "session/prompt":
            self.prompt_sent = True
        while True:
            message = self._receive()
            if "method" in message:
                self._callback(message)
                continue
            if type(message.get("id")) is not int or message["id"] != self.request_id:
                raise ValueError("Unexpected ACP response ID")
            if "error" in message and "result" not in message and isinstance(message["error"], dict):
                # A server error can follow side effects. Only request validation
                # errors establish that a submitted wake is safe to retry.
                if message["error"].get("code") in (-32600, -32601, -32602):
                    raise _Rejected(f"ACP {method} rejected")
                raise ValueError(f"ACP {method} failed")
            if "error" in message or not isinstance(message.get("result"), dict):
                raise ValueError(f"Invalid ACP {method} response")
            return message["result"]

    def _turn(self, cwd, prompt, target):
        init = self._request("initialize", protocolVersion=1, clientCapabilities={})
        if type(init.get("protocolVersion")) is not int or init["protocolVersion"] != 1:
            raise ValueError("Incompatible ACP protocol version")
        if target is None:
            created = self._request("session/new", cwd=str(cwd), mcpServers=[])
            self.session = created.get("sessionId")
            if not isinstance(self.session, str) or not self.session.strip():
                raise ValueError("Missing ACP session ID")
        else:
            caps = init.get("agentCapabilities", {})
            if not isinstance(caps, dict) or caps.get("loadSession") is not True:
                raise ValueError("ACP session/load unavailable")
            self.session = target
            loaded = self._request("session/load", sessionId=target, cwd=str(cwd), mcpServers=[])
            if loaded.get("sessionId", target) != target:
                raise ValueError("ACP loaded a different session")
        return self._request("session/prompt", sessionId=self.session, prompt=[{"type": "text", "text": prompt}])

    def run(self, argv, env, cwd, prompt, target=None):
        self._remaining()
        self.proc = subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0, start_new_session=True,
        )
        try:
            os.set_blocking(self.proc.stdin.fileno(), False)
            os.set_blocking(self.proc.stdout.fileno(), False)
            return self._turn(cwd, prompt, target)
        except (TimeoutError, _Cancelled):
            if self.session:
                self.deadline = time.monotonic() + _GRACE
                self.cancel_event = None
                with suppress(OSError, ValueError):
                    self._send(method="session/cancel", params={"sessionId": self.session})
            raise
        finally:
            with self.proc.stdout:
                self.returncode = _reap(self.proc)


class _Command:
    def __init__(self, spec):
        self.template = command_parts(spec["acp_cmd"])
        self.binary = self.template[0]
        self.model = spec.get("model", "")
        self.env_allowlist = (*BASE_ENV, *spec.get("env_allowlist", ()))

    def _build_env(self, *, env_allowlist=None, disable_dcp_config=False, extra_env=None, **policy):
        allowed = self.env_allowlist
        if env_allowlist is not None:
            allowed = set(allowed).intersection(env_allowlist)
        env = _build_sanitized_env(None, env_allowlist=allowed, **policy)
        if disable_dcp_config:
            env["DCP_CONFIG"] = os.devnull
        if extra_env:
            blocked = {"DCP_TOKEN", "GITHUB_TOKEN", "GH_TOKEN", os.getenv("DCP_TOKEN_ENV", "")}
            for k, v in extra_env.items():
                if k and k not in blocked and isinstance(v, str):
                    env[k] = v
        return env

    def _launch(self, client, cwd, prompt, timeout, *, target=None, model=None, effort="",
                env_allowlist=None, disable_dcp_config=False, extra_env=None, **policy):
        env = self._build_env(env_allowlist=env_allowlist, disable_dcp_config=disable_dcp_config,
                              extra_env=extra_env, **policy)
        values = dict(model=model or self.model, effort=effort, workdir=str(cwd),
                      mode=client.mode, timeout_sec=timeout)
        argv = [part.format_map(values) for part in self.template]
        return client.run(argv, env, cwd, prompt, target)


class ACPHeadlessRunner(_Command):
    def __init__(self, spec, *, name="acp", max_permission=DEFAULT_MAX_PERMISSION):
        super().__init__(spec)
        self.name = name
        self.max_permission = max_permission
        self.schema = spec.get("json_schema")
        self.timeout_sec = spec.get("timeout_sec", 600)

    def run(self, *, mode="readonly", permission: str | None = None, clamp_permission: bool = False,
            prompt, workdir, json_schema=None, timeout_sec=None, profile=None, required_keys=(),
            cancel_event=None, model=None, effort="", session_id="", allowed_paths=None,
            force_sandbox=False, ceiling_override=None, dry_run=False, **policy):
        ceiling = self.max_permission if ceiling_override is None else ceiling_override
        grant = resolve_permission(mode if permission is None else permission, ceiling=ceiling,
                                   clamp=clamp_permission, harness=self.name)
        started = time.monotonic()
        timeout = self.timeout_sec if timeout_sec is None else timeout_sec
        eval_permission = (
            "workspace_dev"
            if force_sandbox and grant.effective_permission == "workspace_full"
            else grant.effective_permission
        )
        evaluator = ACPPermissionEvaluator(eval_permission, Path(workdir), allowed_paths or ())
        if dry_run:
            values = dict(model=getattr(profile, "model", "") or model or self.model,
                          effort=getattr(profile, "effort", "") or effort,
                          workdir=str(evaluator.workdir), mode=eval_permission, timeout_sec=timeout)
            argv = [part.format_map(values) for part in self.template]
            env = self._build_env(**policy)
            return dict(ok=True, dry_run=True, argv=argv, cwd=str(evaluator.workdir),
                        env_keys=sorted(env.keys()), stdin_present=True, elapsed_s=0.0,
                        error=None, **asdict(grant))
        client = _Client(evaluator, timeout, cancel_event)
        if mode == "workspace_write" and grant.effective_permission == "workspace_dev":
            client.mode = mode  # Preserve the legacy launcher placeholder, never a higher grant.
        schema = self.schema if json_schema is None else json_schema
        result = dict(ok=False, cancelled=False, stdout_text="", stderr_text="",
                      raw_output="", payload=None, response="", structured_output=None,
                      denied_actions=[], usage=None, error=None)
        try:
            if schema is not None:
                prompt += "\n\nReturn only a JSON object matching this schema:\n" + json.dumps(schema)
            reply = self._launch(client, evaluator.workdir, prompt, timeout,
                                 target=session_id or None,
                                 model=getattr(profile, "model", "") or model,
                                 effort=getattr(profile, "effort", "") or effort, **policy)
            if client.returncode:
                raise ValueError(f"ACP exit {client.returncode}")
            if reply.get("stopReason") != "end_turn":
                raise ValueError("ACP turn did not complete")
            raw = "".join(client.chunks)
            result.update(stdout_text=raw, raw_output=raw, response=raw)
            payload = raw
            if schema is not None:
                try:
                    keys = required_keys or schema.get("required", ())
                    payload = extract_structured_json_for_schema(raw, required_keys=keys)
                except (ValueError, RecursionError) as exc:
                    result["parse_error"] = str(exc)
                    raise ValueError(f"invalid JSON output: {exc}") from exc
                result["structured_output"] = payload
            result.update(ok=True, payload=payload, session_id=client.session)
        except _Cancelled:
            result.update(cancelled=True, error="cancelled")
        except TimeoutError:
            result.update(error=f"timeout after {timeout}s", uncertain=True)
        except (OSError, EOFError, ValueError) as exc:
            result["error"] = str(exc)[:300]
            if isinstance(exc, EOFError) and client.returncode:
                result["error"] = f"ACP exit {client.returncode}"
        if grant.effective_permission != "readonly" and client.prompt_sent and not result["ok"]:
            result["uncertain"] = True
        decisions = list(client.decisions)
        denied_actions = [
            {"action": d["tool_kind"], "reason_code": d["reason_code"]}
            for d in decisions
            if d.get("decision") == "deny"
        ]
        result.update(asdict(grant), permission_decisions=decisions, denied_actions=denied_actions)
        result.update(returncode=client.returncode, elapsed_s=round(time.monotonic() - started, 2))
        return result


class ACPWakeAdapter(_Command):
    allow_env_session_fallback = False

    def __init__(self, name, spec):
        super().__init__(spec)
        self.name = name
        self.capability = spec.get("wake_mode", CAP_EXTERNAL_QUEUE)

    def diagnose(self):
        return {"name": self.name, "capability": self.capability, "driver": "acp",
                "binary": shutil.which(self.binary)}

    def owns_local_session(self, target_thread):
        return bool(isinstance(target_thread, str) and SESSION_ADDRESS.fullmatch(target_thread)
                    and shutil.which(self.binary))

    def observe_turn_started(self, target_thread, *, after_ts, msg_id):
        # A fresh stdio process cannot observe a prior delivery.
        return False

    def deliver_wake(self, target_thread, ref, *, timeout_seconds=15, allow_headless_resume=False):
        def result(outcome, detail):
            return WakeAttemptResult(outcome, detail, capability=self.capability)

        if (not isinstance(target_thread, str) or not SESSION_ADDRESS.fullmatch(target_thread)
                or target_thread != ref.target_owner_thread):
            return result("failed", "Invalid ACP session address")
        evaluator = ACPPermissionEvaluator("readonly", Path.cwd())
        client = _Client(evaluator, timeout_seconds)
        try:
            prompt = format_fixed_wake_prompt(ref)
            reply = self._launch(client, evaluator.workdir, prompt, timeout_seconds, target=target_thread)
        except (_Rejected, ValidationError) as exc:
            return result("failed", str(exc))
        except (OSError, EOFError, ValueError) as exc:
            return result("uncertain" if client.prompt_sent else "failed", f"ACP delivery: {type(exc).__name__}")
        if reply.get("stopReason") == "end_turn":
            return result("turn_started", "ACP prompt completed")
        if reply.get("queued") is True:
            return result("wake_enqueued", "ACP agent acknowledged queueing")
        return result("uncertain", "ACP prompt completion unconfirmed")
