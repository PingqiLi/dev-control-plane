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
import tempfile
import time
from collections import deque
from contextlib import suppress
from dataclasses import asdict

from ..core.errors import ValidationError
from ..core.harness_policy import SESSION_ADDRESS
from .commands import BASE_ENV, command_parts
from .headless import _build_sanitized_env, _format_timeout_error, extract_structured_json_for_schema
from .permissions import ACPDecision, ACPPermissionEvaluator, DEFAULT_MAX_PERMISSION, resolve_permission
from .protocol import CAP_EXTERNAL_QUEUE, WakeAttemptResult, format_fixed_wake_prompt
from .stream_monitor import StreamTracker

_MAX_BYTES = 8 * 1024 * 1024
_GRACE = 0.25
_AGY_ACP_PROBE_CACHE: dict[tuple[str, int, int], bool] = {}


class ACPStartupError(RuntimeError):
    """Raised before `session/prompt` is sent, enabling safe zero-side-effect CLI fallback."""


class _Cancelled(Exception):
    pass


class _BudgetExceeded(Exception):
    pass


class _IdleTimeout(TimeoutError):
    pass


class _WallTimeout(TimeoutError):
    pass


class _Rejected(ValueError):
    """The agent rejected the request before running it."""


def supports_agy_acp(binary: str | None) -> bool:
    """Return True if `binary` advertises the native `agy acp` stdio server."""
    if not binary:
        return False
    path = Path(binary)
    try:
        st = path.stat()
    except OSError:
        return False
    key = (str(path.resolve()), st.st_mtime_ns, st.st_size)
    cached = _AGY_ACP_PROBE_CACHE.get(key)
    if cached is not None:
        return cached
    ok = False
    try:
        with tempfile.TemporaryDirectory(prefix="dcp-probe-") as probe_dir:
            proc = subprocess.run(
                [str(path), "acp", "--help"],
                cwd=probe_dir,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                timeout=2.5,
                check=False,
            )
        out = proc.stdout or ""
        ok = proc.returncode == 0 and ("Agent Client Protocol" in out or "--stdio" in out)
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    _AGY_ACP_PROBE_CACHE[key] = ok
    return ok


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
    def __init__(self, evaluator, timeout, cancel_event=None, *, idle_timeout=None, tracker: StreamTracker | None = None,
                 started_mono=None):
        if timeout is not None and (
            isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout < 0
        ):
            raise ValueError("timeout_sec must be non-negative and finite")
        if idle_timeout is not None and (
            isinstance(idle_timeout, bool) or not isinstance(idle_timeout, (int, float)) or not math.isfinite(idle_timeout) or idle_timeout < 0
        ):
            raise ValueError("idle_timeout_sec must be non-negative and finite")
        self.wall_timeout = None if (timeout is None or timeout == 0) else float(timeout)
        self.idle_timeout = None if (idle_timeout is None or idle_timeout == 0) else float(idle_timeout)
        if self.wall_timeout is None and self.idle_timeout is None:
            raise ValueError("timeout_sec must be positive and finite")
        now = time.monotonic()
        started = now if started_mono is None else started_mono
        self.deadline = started + self.wall_timeout if self.wall_timeout is not None else None
        self.last_activity = now
        self.cancel_event = cancel_event
        self.tracker = tracker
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
        self.model = ""
        self.effort = ""
        self.configure = False

    def _touch(self):
        self.last_activity = time.monotonic()

    def _remaining(self):
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise _Cancelled
        if self.tracker is not None:
            self.tracker.flush_if_due()
            if self.prompt_sent:
                reason = self.tracker.budget_exceeded_reason()
                if reason is not None:
                    raise _BudgetExceeded(reason)
        now = time.monotonic()
        waits: list[float] = []
        if self.deadline is not None:
            rem_wall = self.deadline - now
            if rem_wall <= 0:
                raise _WallTimeout("ACP wall timeout")
            waits.append(rem_wall)
        if self.idle_timeout is not None:
            last = self.tracker.last_activity_mono if self.tracker is not None else self.last_activity
            rem_idle = (last + self.idle_timeout) - now
            if rem_idle <= 0:
                raise _IdleTimeout("ACP idle timeout")
            waits.append(rem_idle)
        remaining = min(waits) if waits else 0.1
        return min(remaining, 0.1) if (self.cancel_event is not None or self.idle_timeout is not None) else remaining

    def _send(self, **message):
        data = memoryview((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
        stream = self.proc.stdin
        while data:
            _, ready, _ = select.select([], [stream], [], self._remaining())
            if ready:
                self._remaining()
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
        self._touch()
        if "id" in message:
            if method == "session/request_permission":
                session = self.session if self.prompt_sent else None
                reply, decision = _permission(params, session, self.evaluator)
                self.decisions.append(asdict(decision))
                if self.tracker is not None:
                    self.tracker.record_acp_update({
                        "sessionUpdate": "tool_call_update",
                        "title": f"permission:{decision.tool_kind}",
                        "status": decision.decision,
                    })
                self._send(id=message["id"], result=reply)
            else:
                self._send(id=message["id"], error={"code": -32601, "message": "Method not found"})
        elif method == "session/update" and self.prompt_sent and isinstance(params, dict):
            # session/load replays history. Never use that as output or wake evidence.
            if params.get("sessionId") != self.session:
                return
            update = params.get("update")
            if isinstance(update, dict):
                if self.tracker is not None:
                    self.tracker.record_acp_update(update)
                if update.get("sessionUpdate") == "agent_message_chunk":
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

    def _configure_session(self, session_meta: dict, *, model: str = "", effort: str = "", permission: str = "") -> None:
        """Apply mode, model and thought_level when advertised by the ACP server."""
        if not isinstance(session_meta, dict) or not self.session:
            return
        modes = session_meta.get("modes")
        if isinstance(modes, dict):
            avail_modes = {m.get("id") for m in (modes.get("availableModes") or []) if isinstance(m, dict) and m.get("id")}
            desired_mode = "plan" if permission == "readonly" else "auto"
            if desired_mode in avail_modes and modes.get("currentModeId") != desired_mode:
                with suppress(ValueError, _Rejected):
                    self._request("session/set_mode", sessionId=self.session, modeId=desired_mode)

        models = session_meta.get("models")
        avail_models = {
            m.get("modelId")
            for m in (models.get("availableModels") or [])
            if isinstance(models, dict) and isinstance(m, dict) and m.get("modelId")
        }
        config_opts = {
            o.get("id"): o
            for o in (session_meta.get("configOptions") or [])
            if isinstance(o, dict) and o.get("id")
        }
        model_set = False
        if model and model in avail_models:
            if not isinstance(models, dict) or models.get("currentModelId") != model:
                with suppress(ValueError, _Rejected):
                    self._request("session/set_model", sessionId=self.session, modelId=model)
            model_set = True
        elif model and "model" in config_opts:
            opt = config_opts["model"]
            valid_vals = {o.get("value") for o in (opt.get("options") or []) if isinstance(o, dict)}
            if model in valid_vals and opt.get("currentValue") != model:
                with suppress(ValueError, _Rejected):
                    self._request("session/set_config_option", sessionId=self.session, configId="model", value=model)
            model_set = True

        if effort and "thought_level" in config_opts:
            opt = config_opts["thought_level"]
            valid_vals = {o.get("value") for o in (opt.get("options") or []) if isinstance(o, dict)}
            # Avoid redundant thought_level override if the selected modelId already encodes -<effort>.
            already_encoded = bool(model_set and model and model.lower().endswith(f"-{effort.lower()}"))
            if effort in valid_vals and not already_encoded and opt.get("currentValue") != effort:
                with suppress(ValueError, _Rejected):
                    self._request("session/set_config_option", sessionId=self.session, configId="thought_level", value=effort)

    def _turn(self, cwd, prompt, target, *, model: str = "", effort: str = "", configure: bool = False):
        init = self._request("initialize", protocolVersion=1, clientCapabilities={})
        if type(init.get("protocolVersion")) is not int or init["protocolVersion"] != 1:
            raise ValueError("Incompatible ACP protocol version")
        caps = init.get("agentCapabilities", {})
        caps_dict = caps if isinstance(caps, dict) else {}
        if target is None:
            session_meta = self._request("session/new", cwd=str(cwd), mcpServers=[])
            self.session = session_meta.get("sessionId")
            if not isinstance(self.session, str) or not self.session.strip():
                raise ValueError("Missing ACP session ID")
        else:
            if caps_dict.get("loadSession") is not True:
                raise ValueError("ACP session/load unavailable")
            self.session = target
            session_meta = self._request("session/load", sessionId=target, cwd=str(cwd), mcpServers=[])
            if session_meta.get("sessionId", target) != target:
                raise ValueError("ACP loaded a different session")
        if self.tracker is not None:
            self.tracker.set_session_id(self.session)
        if configure:
            self._configure_session(session_meta, model=model, effort=effort, permission=self.evaluator.permission)
        reply = self._request("session/prompt", sessionId=self.session, prompt=[{"type": "text", "text": prompt}])
        sess_caps = caps_dict.get("sessionCapabilities")
        if isinstance(sess_caps, dict) and "close" in sess_caps and self.session:
            with suppress(OSError, ValueError, TimeoutError):
                self._request("session/close", sessionId=self.session)
        return reply

    def run(self, argv, env, cwd, prompt, target=None):
        self._remaining()
        self.proc = subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0, start_new_session=True,
        )
        try:
            os.set_blocking(self.proc.stdin.fileno(), False)
            os.set_blocking(self.proc.stdout.fileno(), False)
            return self._turn(cwd, prompt, target, model=self.model, effort=self.effort, configure=self.configure)
        except (TimeoutError, _Cancelled, _BudgetExceeded):
            if self.prompt_sent:
                self.deadline = time.monotonic() + _GRACE
                self.idle_timeout = None
                self.cancel_event = None
                self.tracker = None  # Do not re-raise the exhausted budget while cancelling.
                with suppress(OSError, ValueError, TimeoutError):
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
                configure=False, env_allowlist=None, disable_dcp_config=False, extra_env=None, **policy):
        env = self._build_env(env_allowlist=env_allowlist, disable_dcp_config=disable_dcp_config,
                              extra_env=extra_env, **policy)
        chosen_model = model or self.model
        values = dict(model=chosen_model, effort=effort, workdir=str(cwd),
                      mode=client.mode, timeout_sec=timeout)
        argv = [part.format_map(values) for part in self.template]
        client.model = chosen_model
        client.effort = effort
        client.configure = configure
        return client.run(argv, env, cwd, prompt, target)


class ACPHeadlessRunner(_Command):
    def __init__(self, spec, *, name="acp", max_permission=DEFAULT_MAX_PERMISSION):
        super().__init__(spec)
        self.name = name
        self.max_permission = max_permission
        self.schema = spec.get("json_schema")
        self.timeout_sec = spec.get("timeout_sec", 600)

    def supports_streaming(self, permission: str = "readonly", *, stream_events: bool = True) -> bool:
        return True

    def run(self, *, mode="readonly", permission: str | None = None, clamp_permission: bool = False,
            prompt, workdir, json_schema=None, timeout_sec=None, idle_timeout_sec=None, profile=None,
            required_keys=(), cancel_event=None, model=None, effort="", session_id="", allowed_paths=None,
            force_sandbox=False, ceiling_override=None, dry_run=False,
            persist_session=False, stream_events=False, artifacts_dir=None, on_progress=None,
            max_tool_calls=None, max_tokens=None, max_turns=None, max_budget_usd=None,
            transport="protocol", configure_session=False, raise_on_startup_error=False, started_mono=None, **policy):
        ceiling = self.max_permission if ceiling_override is None else ceiling_override
        grant = resolve_permission(mode if permission is None else permission, ceiling=ceiling,
                                   clamp=clamp_permission, harness=self.name)
        started = started_mono if started_mono is not None else time.monotonic()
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
            return dict(ok=True, dry_run=True, transport="acp",
                        capabilities={"streaming": True, "steer": False, "graceful_interrupt": True},
                        argv=argv, cwd=str(evaluator.workdir),
                        env_keys=sorted(env.keys()), stdin_present=True, elapsed_s=0.0,
                        error=None, **asdict(grant))
        def _wrapped_progress(update: dict) -> None:
            if on_progress is not None:
                on_progress({
                    "transport": "acp",
                    "capabilities": {"streaming": True, "steer": False, "graceful_interrupt": True},
                    **update,
                })

        tracker = StreamTracker(
            self.name,
            artifacts_dir=artifacts_dir,
            on_progress=_wrapped_progress if on_progress is not None else None,
            max_tool_calls=max_tool_calls,
            max_tokens=max_tokens,
        )
        client = _Client(evaluator, timeout, cancel_event, idle_timeout=idle_timeout_sec, tracker=tracker,
                         started_mono=started)
        if mode == "workspace_write" and grant.effective_permission == "workspace_dev":
            client.mode = mode  # Preserve the legacy launcher placeholder, never a higher grant.
        schema = self.schema if json_schema is None else json_schema
        result = dict(ok=False, cancelled=False, transport="acp",
                      capabilities={"streaming": True, "steer": False, "graceful_interrupt": True},
                      stdout_text="", stderr_text="", raw_output="", payload=None, response="",
                      structured_output=None, denied_actions=[], usage=None, error=None)
        try:
            if schema is not None:
                prompt += "\n\nReturn only a JSON object matching this schema:\n" + json.dumps(schema)
            reply = self._launch(client, evaluator.workdir, prompt, 0 if client.wall_timeout is None else timeout,
                                 target=session_id or None,
                                 model=getattr(profile, "model", "") or model,
                                 effort=getattr(profile, "effort", "") or effort,
                                 configure=configure_session, **policy)
            if client.returncode:
                raise ValueError(f"ACP exit {client.returncode}")
            if reply.get("stopReason") != "end_turn":
                raise ValueError("ACP turn did not complete")
            raw = "".join(client.chunks)
            turn_usage = (
                ((reply.get("_meta") or {}).get("antigravity") or {}).get("turnUsage")
                if isinstance(reply.get("_meta"), dict)
                else None
            ) or reply.get("usage")
            if isinstance(turn_usage, dict):
                result["usage"] = turn_usage
                tracker.usage = turn_usage
            if reason := tracker.budget_exceeded_reason():
                raise _BudgetExceeded(reason)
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
            if artifacts_dir is not None:
                with suppress(OSError):
                    (Path(artifacts_dir) / "partial_response.txt").unlink(missing_ok=True)
        except _Cancelled:
            result.update(cancelled=True, error_code="cancelled", error="cancelled")
        except _BudgetExceeded as exc:
            result.update(
                error_code="budget_exceeded",
                budget_detected_at="completion" if result["usage"] is not None else "runtime",
                error=str(exc),
                uncertain=grant.effective_permission != "readonly",
            )
        except _IdleTimeout:
            elapsed_now = round(time.monotonic() - started, 2)
            result.update(
                error_code="idle_timeout",
                timeout_kind="idle",
                error=_format_timeout_error("idle_timeout", client.idle_timeout, elapsed_now, tracker.progress_snapshot()),
                uncertain=True,
            )
        except TimeoutError:
            elapsed_now = round(time.monotonic() - started, 2)
            result.update(
                error_code="wall_timeout",
                timeout_kind="wall",
                error=_format_timeout_error("wall_timeout", client.wall_timeout, elapsed_now, tracker.progress_snapshot()),
                uncertain=True,
            )
        except (OSError, EOFError, ValueError) as exc:
            if raise_on_startup_error and not client.prompt_sent:
                raise ACPStartupError(str(exc)) from exc
            result["error"] = str(exc)[:300]
            if isinstance(exc, EOFError) and client.returncode:
                result["error"] = f"ACP exit {client.returncode}"
        finally:
            tracker.close()
        if client.session and not result.get("session_id"):
            result["session_id"] = client.session
        result["resumable"] = bool(result.get("session_id"))
        result["progress"] = tracker.progress_snapshot()
        result["partial_response_preview"] = None if result["ok"] else tracker.partial_response_preview()
        result["events_file"] = str(tracker.events_path) if tracker.events_path else None
        result["partial_response_file"] = None if result["ok"] else (str(tracker.partial_response_path) if tracker.partial_response_path else None)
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


def run_native_agy_acp(
    *,
    binary: str,
    effective_permission: str,
    ceiling: str,
    force_sandbox: bool,
    extra_env_allowlist: tuple[str, ...] = (),
    **kwargs,
) -> dict:
    """Run one Antigravity turn through the built-in `agy acp` stdio server."""
    cmd = [binary, "acp"]
    if effective_permission == "workspace_full" and not force_sandbox:
        cmd.append("--dangerously-skip-permissions")
    else:
        cmd.append("--sandbox")
    runner = ACPHeadlessRunner(
        {
            "acp_cmd": cmd,
            "env_allowlist": (
                "GEMINI_API_KEY", "GOOGLE_API_KEY", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                "XDG_CACHE_HOME", "SSL_CERT_FILE", *extra_env_allowlist,
            ),
        },
        name="antigravity",
        max_permission=ceiling,
    )
    return runner.run(
        permission=effective_permission,
        ceiling_override=ceiling,
        force_sandbox=force_sandbox,
        configure_session=True,
        raise_on_startup_error=True,
        **kwargs,
    )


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
