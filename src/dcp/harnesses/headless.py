from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable, TYPE_CHECKING
from types import SimpleNamespace
from urllib.error import URLError

from .permissions import DEFAULT_MAX_PERMISSION, resolve_permission
from .stream_monitor import (
    DEFAULT_TERMINATE_GRACE_SEC,
    StreamTracker,
    run_streaming_popen,
)

if TYPE_CHECKING:
    from .registry import HarnessRegistry

# Both built-in harnesses share this outer allowance for process cleanup and reporting.
_SUBPROCESS_GRACE_SEC = 30

RUNTIME_ENV = (
    "HOME", "USER", "PATH", "LANG", "LC_ALL", "TMPDIR", "TERM", "SYSTEMROOT", "CODEX_HOME",
    "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
    "XDG_RUNTIME_DIR", "XDG_CONFIG_DIRS", "XDG_DATA_DIRS", "OPENAI_API_KEY", "GEMINI_API_KEY",
    "GOOGLE_API_KEY", "ANTHROPIC_API_KEY", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE",
)

AGY_READONLY_SETTINGS: dict[str, Any] = {
    "permissions": {
        "allow": [
            "command(git show *)",
            "command(git log *)",
            "command(git diff *)",
            "command(git status*)",
            "command(git grep *)",
            "command(git rev-parse *)",
            "command(git ls-files *)",
            "command(rg *)",
            "command(ls *)",
            "command(wc *)",
            "command(head *)",
            "command(tail *)",
        ],
        "deny": [
            "write_to_file",
            "replace_file_content",
            "multi_replace_file_content",
            "sed_file",
            "notebook_edit",
            "invoke_subagent",
            "define_subagent",
            "schedule",
            "run_workflow",
            "swarm",
            "browser_subagent",
            "open_browser_url",
            "generate_image",
            "command(git commit *)",
            "command(git push *)",
            "command(git checkout *)",
            "command(git reset *)",
            "command(rm *)",
        ],
    }
}

AGY_REVIEW_STYLE_PROMPT: str = (
    "<communication_style>\n"
    "编写 summary、findings[].detail、questions[].question 与 options[].label / detail 时请遵循：\n"
    "沿用用户和参考资料里的用词。如果技术细节和专业术语能让解释更准确，就保留它们。用主动语态，把紧密相关的内容放在一起说。"
    "先讲重点，避免让读者看到后文才明白前面在指什么。给用户足够的背景，让他们能跟上你的思路。\n"
    "写最终答复与决策问题时，假设这是用户第一次看到你的工作成果：即使用户跳过了全部进度更新，也应该能直接读懂并立刻做决策。"
    "面向实际读者重新组织语言，避免照搬工作过程中的表达，也别沿用工具调用或子代理之间使用的临时代称、行话和缩写。\n"
    "</communication_style>"
)


@dataclass(frozen=True)
class PreparedReviewerInvocation:
    """Self-contained subprocess plan produced by a `ReviewerHarness`."""

    argv: tuple[str, ...]
    cwd: Path
    env: dict[str, str] | None = None
    stdin_text: str | None = None
    output_file: Path | None = None
    terminate_after_sec: float | None = None
    request: Callable[[dict[str, str]], str] | None = None
    supports_streaming: bool = False


@runtime_checkable
class ReviewerHarness(Protocol):
    """Minimal contract for a read-only non-interactive reviewer CLI harness."""

    name: str

    def prepare_invocation(
        self,
        profile: Any,
        *,
        prompt: str,
        schema: dict[str, Any],
        workdir: Path,
        temp_dir: Path,
        schema_path: Path,
        output_file: Path,
        settings_path: Path | None = None,
    ) -> PreparedReviewerInvocation:
        """Build the read-only CLI invocation (and write any harness-specific temp config)."""
        ...

    def extract_output(
        self,
        profile: Any,
        *,
        stdout_text: str,
        stderr_text: str,
        output_file: Path | None,
    ) -> str:
        """Return the raw structured verdict text from `output_file` or `stdout_text`."""
        ...


class AgyReviewerHarness:
    """Built-in read-only harness for Antigravity (`agy`) CLI."""

    name = "antigravity"

    def prepare_invocation(
        self,
        profile: Any,
        *,
        prompt: str,
        schema: dict[str, Any],
        workdir: Path,
        temp_dir: Path,
        schema_path: Path,
        output_file: Path,
        settings_path: Path | None = None,
    ) -> PreparedReviewerInvocation:
        binary = profile.binary or shutil.which("agy") or str(Path.home() / ".local/bin/agy")
        eff_settings = settings_path
        if eff_settings is None and temp_dir.is_dir():
            eff_settings = temp_dir / "agy_readonly_settings.json"
            if not eff_settings.exists():
                eff_settings.write_text(
                    json.dumps(AGY_READONLY_SETTINGS, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
        wants_review_style = bool(
            getattr(profile, "include_review_style", False)
            or "<tasks_under_review>" in prompt
        )
        effective_prompt = (
            f"{prompt.rstrip()}\n\n{AGY_REVIEW_STYLE_PROMPT}\n"
            if schema is not None and wants_review_style and "<communication_style>" not in prompt
            else prompt
        )
        cmd: list[str] = [binary, "--sandbox", "--disable-slash-commands"]
        if eff_settings is not None:
            cmd.extend(["--settings", str(eff_settings)])
        if profile.model:
            cmd.extend(["--model", profile.model])
        if profile.effort and not profile.model.lower().endswith(f"-{profile.effort.lower()}"):
            cmd.extend(["--effort", profile.effort])
        session_id = str(getattr(profile, "session_id", "") or "").strip()
        if session_id:
            cmd.extend(["--conversation", session_id])
        cmd.extend(["--output-format", "json"])
        if schema is not None:
            cmd.extend(["--json-schema", str(schema_path)])
        timeout_arg = 0 if (profile.timeout_sec is None or profile.timeout_sec == 0) else profile.timeout_sec
        cmd.extend(["--print-timeout", f"{timeout_arg}s", "--print", effective_prompt])
        return PreparedReviewerInvocation(argv=tuple(cmd), cwd=workdir)

    def extract_output(
        self,
        profile: Any,
        *,
        stdout_text: str,
        stderr_text: str,
        output_file: Path | None,
    ) -> str:
        return stdout_text


class CodexReviewerHarness:
    """Built-in read-only harness for OpenAI Codex (`codex`) CLI."""

    name = "codex"

    def prepare_invocation(
        self,
        profile: Any,
        *,
        prompt: str,
        schema: dict[str, Any],
        workdir: Path,
        temp_dir: Path,
        schema_path: Path,
        output_file: Path,
        settings_path: Path | None = None,
    ) -> PreparedReviewerInvocation:
        from .builtins import resolve_codex_binary
        binary = profile.binary or resolve_codex_binary() or "codex"
        in_git_repo = any((p / ".git").exists() for p in (workdir, *workdir.parents))
        session_id = str(getattr(profile, "session_id", "") or "").strip()
        persist_session = bool(getattr(profile, "persist_session", False))
        stream_events = bool(getattr(profile, "stream_events", False))
        terminate_sec = None if (profile.timeout_sec is None or profile.timeout_sec == 0) else profile.timeout_sec
        if session_id:
            cmd_parts = [
                binary,
                "exec",
                "resume",
                "--json",
                "-c",
                'sandbox_mode="read-only"',
            ]
            if not in_git_repo:
                cmd_parts.append("--skip-git-repo-check")
            if profile.model:
                cmd_parts.extend(["--model", profile.model])
            if profile.effort:
                cmd_parts.extend(["-c", f'model_reasoning_effort="{profile.effort}"'])
            if schema is not None:
                cmd_parts.extend(["--output-schema", str(schema_path)])
            cmd_parts.extend(["-o", str(output_file)])
            if prompt.startswith("-") or session_id.startswith("-"):
                cmd_parts.append("--")
            cmd_parts.extend([session_id, prompt])
            supports_streaming = True
        else:
            cmd_parts = [binary, "exec"]
            if stream_events:
                cmd_parts.append("--json")
            cmd_parts.extend(["--sandbox", "read-only"])
            if not persist_session:
                cmd_parts.append("--ephemeral")
            if not in_git_repo:
                cmd_parts.append("--skip-git-repo-check")
            cmd_parts.extend(["-C", str(workdir)])
            if profile.model:
                cmd_parts.extend(["--model", profile.model])
            if profile.effort:
                cmd_parts.extend(["-c", f'model_reasoning_effort="{profile.effort}"'])
            if schema is not None:
                cmd_parts.extend(["--output-schema", str(schema_path)])
            cmd_parts.extend(["-o", str(output_file)])
            if prompt.startswith("-"):
                cmd_parts.append("--")
            cmd_parts.append(prompt)
            supports_streaming = stream_events
        # Codex has no --print-timeout. The supervisor enforces idle/wall limits
        # via stream_monitor with graceful SIGTERM before PGID cleanup.
        return PreparedReviewerInvocation(
            argv=tuple(cmd_parts),
            cwd=workdir,
            output_file=output_file,
            terminate_after_sec=terminate_sec,
            supports_streaming=supports_streaming,
        )

    def extract_output(
        self,
        profile: Any,
        *,
        stdout_text: str,
        stderr_text: str,
        output_file: Path | None,
    ) -> str:
        if output_file is not None and output_file.exists():
            return output_file.read_text(encoding="utf-8")
        return stdout_text


def extract_structured_json_for_schema(
    raw_text: str,
    *,
    required_keys: frozenset[str] | set[str] = frozenset(),
) -> dict[str, Any]:
    """Parse JSON object directly or unwrap CLI envelope (`structured_output`/`result`/`output`/`response`/`text`/`content`)."""
    text = raw_text.strip()
    if not text:
        raise ValueError("empty harness output")

    def _matches(obj: Any) -> bool:
        return isinstance(obj, dict) and (not required_keys or set(required_keys).issubset(obj))

    parsed = json.loads(text)
    if required_keys and _matches(parsed):
        return parsed
    if isinstance(parsed, dict):
        for key in ("structured_output", "result", "output", "response", "text", "content"):
            inner = parsed.get(key)
            if _matches(inner):
                return inner
            if isinstance(inner, str) and inner.strip():
                inner_s = inner.strip()
                if inner_s.startswith("```"):
                    lines = [line for line in inner_s.splitlines() if not line.strip().startswith("```")]
                    inner_s = "\n".join(lines).strip()
                try:
                    obj = json.loads(inner_s)
                except ValueError:
                    continue
                if _matches(obj):
                    return obj
    if _matches(parsed):
        return parsed
    raise ValueError("harness output did not match expected JSON schema")


def _build_sanitized_env(
    base_env: dict[str, str] | None,
    *,
    strip_env_prefixes: tuple[str, ...] = (),
    strip_env_keys: frozenset[str] = frozenset(),
    strip_env_values: frozenset[str] = frozenset(),
    env_allowlist=None,
) -> dict[str, str]:
    sensitive = {"DCP_TOKEN", "GITHUB_TOKEN", "GH_TOKEN", os.getenv("DCP_TOKEN_ENV", "")}
    strip_env_keys = frozenset(strip_env_keys) | sensitive
    strip_env_values = frozenset(strip_env_values) | {os.getenv(k) for k in sensitive if k}
    src = dict(os.environ) if base_env is None else dict(base_env)
    nonempty_vals = {v for v in strip_env_values if v}
    return {
        k: v
        for k, v in src.items()
        if (env_allowlist is None or k in env_allowlist) and k not in strip_env_keys
        and not any(k.startswith(pref) for pref in strip_env_prefixes)
        and v not in nonempty_vals
    }


def run_readonly_harness_json(
    profile: Any,
    *,
    prompt: str,
    schema: dict[str, Any],
    workdir: Path,
    required_keys: frozenset[str] | set[str] = frozenset(),
    cancel_event: threading.Event | None = None,
    registry: HarnessRegistry | None = None,
    strip_env_prefixes: tuple[str, ...] = (),
    strip_env_keys: frozenset[str] = frozenset(),
    strip_env_values: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Run one read-only CLI harness subprocess for a given JSON schema and extract parsed JSON."""
    if cancel_event is not None and cancel_event.is_set():
        return {
            "ok": False,
            "cancelled": True,
            "elapsed_s": 0.0,
            "returncode": None,
            "stdout_text": "",
            "stderr_text": "",
            "raw_output": "",
            "payload": None,
            "error": "cancelled",
        }
    from .registry import default_harness_registry

    reg = registry or getattr(profile, "registry", None) or default_harness_registry()
    try:
        capability = reg.resolve(profile.cli).headless_run
    except ValueError as exc:
        return _failure(str(exc))
    return capability.run(mode="readonly", prompt=prompt, workdir=workdir, json_schema=schema,
                          profile=profile, timeout_sec=profile.timeout_sec, required_keys=required_keys,
                          cancel_event=cancel_event, strip_env_prefixes=strip_env_prefixes,
                          strip_env_keys=strip_env_keys, strip_env_values=strip_env_values)


def _failure(error):
    return dict(ok=False, cancelled=False, elapsed_s=0, returncode=None, stdout_text="",
                stderr_text="", raw_output="", payload=None, error=f"cli_unavailable: {error}")


def _parse_json_object(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if not stripped or not stripped.startswith("{"):
        return None
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def normalize_harness_output(
    harness_name: str,
    *,
    raw: str,
    stdout_text: str,
    stderr_text: str,
    payload: Any = None,
) -> dict[str, Any]:
    """Normalize per-harness JSON/JSONL envelopes and surface headless tool permission denials."""
    out: dict[str, Any] = {
        "response": raw if isinstance(raw, str) else "",
        "structured_output": payload if isinstance(payload, dict) else None,
        "denied_actions": [],
        "usage": None,
    }
    session_id: str | None = None
    failure: tuple[str, str] | None = None

    if harness_name == "antigravity":
        envelope = _parse_json_object(stdout_text)
        if envelope and (
            "conversation_id" in envelope
            or "denied_actions" in envelope
            or ("status" in envelope and "response" in envelope)
        ):
            cid = envelope.get("conversation_id") or envelope.get("session_id")
            if isinstance(cid, str) and cid:
                session_id = cid
            resp = envelope.get("response")
            out["response"] = resp if isinstance(resp, str) else ""
            if isinstance(envelope.get("structured_output"), dict):
                out["structured_output"] = envelope["structured_output"]
            if isinstance(envelope.get("usage"), dict):
                out["usage"] = envelope["usage"]
            denied = envelope.get("denied_actions")
            if isinstance(denied, list):
                out["denied_actions"] = denied
            status = envelope.get("status")
            if isinstance(status, str) and status and status != "SUCCESS":
                err_msg = str(envelope.get("error") or f"antigravity returned status {status}").strip()
                failure = ("harness_status_error", err_msg[:500])
            elif out["denied_actions"] and not out["response"].strip() and out["structured_output"] is None:
                labels = [
                    str(item.get("display_name") or item.get("action") or "tool")
                    if isinstance(item, dict)
                    else str(item)
                    for item in out["denied_actions"]
                ]
                hint = stderr_text.strip().splitlines()[-1] if stderr_text.strip() else ""
                detail = f"antigravity auto-denied tool permission ({', '.join(labels)}) with empty response"
                if hint:
                    detail = f"{detail}: {hint}"
                failure = ("tool_permission_denied", detail[:500])
    elif harness_name == "codex":
        messages: list[str] = []
        for line in stdout_text.splitlines():
            event = _parse_json_object(line)
            if not event:
                continue
            etype = event.get("type")
            if etype == "thread.started" and isinstance(event.get("thread_id"), str):
                session_id = event["thread_id"]
            elif etype == "item.completed":
                item = event.get("item")
                if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                    messages.append(item["text"])
            elif etype == "turn.completed" and isinstance(event.get("usage"), dict):
                out["usage"] = event["usage"]
        if messages and (not raw or raw == stdout_text):
            out["response"] = "\n".join(messages)
    elif harness_name == "claude-code":
        envelope = _parse_json_object(stdout_text)
        if envelope and ("result" in envelope or "session_id" in envelope):
            sid = envelope.get("session_id")
            if isinstance(sid, str) and sid:
                session_id = sid
            if isinstance(envelope.get("result"), str):
                out["response"] = envelope["result"]
            if isinstance(envelope.get("structured_output"), dict):
                out["structured_output"] = envelope["structured_output"]
            if isinstance(envelope.get("usage"), dict):
                out["usage"] = envelope["usage"]
            subtype = str(envelope.get("subtype") or "")
            if subtype in ("error_max_turns", "error_max_budget_usd"):
                err_msg = str(envelope.get("result") or f"claude-code reached {subtype}").strip()
                failure = ("budget_exceeded", err_msg[:500])
            elif envelope.get("is_error") is True:
                err_msg = str(envelope.get("result") or "claude-code returned is_error=true").strip()
                failure = ("harness_status_error", err_msg[:500])
        else:
            # Handle `--output-format stream-json --verbose` NDJSON stream.
            texts: list[str] = []
            result_env: dict[str, Any] | None = None
            for line in stdout_text.splitlines():
                ev = _parse_json_object(line)
                if not ev:
                    continue
                sid = ev.get("session_id")
                if isinstance(sid, str) and sid:
                    session_id = sid
                etype = ev.get("type")
                if etype == "assistant" and isinstance(ev.get("message"), dict):
                    for block in ev["message"].get("content") or ():
                        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                            texts.append(block["text"])
                elif etype == "result":
                    result_env = ev
            if result_env is not None:
                if isinstance(result_env.get("result"), str):
                    out["response"] = result_env["result"]
                elif texts:
                    out["response"] = "\n".join(texts)
                if isinstance(result_env.get("structured_output"), dict):
                    out["structured_output"] = result_env["structured_output"]
                if isinstance(result_env.get("usage"), dict):
                    out["usage"] = result_env["usage"]
                subtype = str(result_env.get("subtype") or "")
                if subtype in ("error_max_turns", "error_max_budget_usd"):
                    err_msg = str(result_env.get("result") or f"claude-code reached {subtype}").strip()
                    failure = ("budget_exceeded", err_msg[:500])
                elif result_env.get("is_error") is True:
                    err_msg = str(result_env.get("result") or "claude-code returned is_error=true").strip()
                    failure = ("harness_status_error", err_msg[:500])
            elif texts and (not raw or raw == stdout_text):
                out["response"] = "\n".join(texts)

    if session_id:
        out["session_id"] = session_id
    if failure is not None:
        out["_failure"] = failure
    return out


class HeadlessRunner:
    def __init__(self, reviewer, writer=None, *, name=None, full_writer=None, max_permission=DEFAULT_MAX_PERMISSION,
                 model="", schema=None, timeout_sec=600, binary="", env_allowlist=()):
        self.name = name or getattr(reviewer or writer or full_writer, "name", "harness")
        self.max_permission = max_permission
        self.binary = binary
        self.model = model
        self.schema = schema
        self.timeout_sec = timeout_sec
        self.env_allowlist = tuple(env_allowlist)
        self.reviewer = reviewer
        self.writer = writer
        self.full_writer = full_writer

    def _native_protocol_kind(self, permission: str, *, transport: str = "auto") -> tuple[str | None, str]:
        """Determine whether a built-in bidirectional protocol driver should handle this run."""
        if transport not in ("auto", "protocol"):
            return None, ""
        from .commands import WorkspaceInvocation
        slot = {"readonly": self.reviewer, "workspace_dev": self.writer, "workspace_full": self.full_writer}.get(permission)
        if self.name == "codex" and (isinstance(slot, CodexReviewerHarness) or isinstance(slot, WorkspaceInvocation)):
            from .builtins import resolve_codex_binary
            from .codex_app_server import supports_codex_app_server
            binary = self.binary or resolve_codex_binary() or ""
            if binary and (transport == "protocol" or supports_codex_app_server(binary)):
                return "codex_app_server", binary
        if self.name == "antigravity" and (isinstance(slot, AgyReviewerHarness) or isinstance(slot, WorkspaceInvocation)):
            from .acp import supports_agy_acp
            from .presets import find_binary
            binary = self.binary or find_binary(("agy",)) or ""
            if binary and (transport == "protocol" or supports_agy_acp(binary)):
                return "acp", binary
        return None, ""

    def supports_streaming(
        self, permission: str = "readonly", *, stream_events: bool = True, transport: str = "auto"
    ) -> bool:
        proto, _ = self._native_protocol_kind(permission, transport=transport)
        if proto is not None:
            return True
        harness = {"readonly": self.reviewer, "workspace_dev": self.writer, "workspace_full": self.full_writer}.get(permission)
        if harness is None:
            return False
        if isinstance(harness, CodexReviewerHarness):
            return bool(stream_events)
        fn = getattr(harness, "_supports_streaming", None)
        if callable(fn):
            try:
                return bool(fn(stream_events=stream_events))
            except TypeError:
                return bool(fn())
        return False

    def run(self, *, mode="readonly", permission: str | None = None, clamp_permission: bool = False,
            prompt, workdir, json_schema=None, timeout_sec=None, idle_timeout_sec=None, profile=None,
            required_keys=(), cancel_event=None, model=None, effort: str = "", session_id: str = "",
            force_sandbox: bool = False, ceiling_override: str | None = None,
            extra_env: dict[str, str] | None = None, dry_run: bool = False,
            persist_session: bool = False, stream_events: bool = False,
            artifacts_dir: Path | None = None,
            on_progress: Callable[[dict[str, Any]], None] | None = None,
            transport: str = "cli", max_tool_calls: int | None = None, max_tokens: int | None = None,
            max_turns: int | None = None, max_budget_usd: float | None = None, **env_policy):
        ceiling = self.max_permission if ceiling_override is None else ceiling_override
        grant = resolve_permission(mode if permission is None else permission, ceiling=ceiling,
                                   clamp=clamp_permission, harness=self.name)
        harness = {"readonly": self.reviewer, "workspace_dev": self.writer,
                   "workspace_full": self.full_writer}[grant.effective_permission]
        if harness is None:
            return {**_failure(f"{self.name}: {grant.effective_permission} unavailable"), **asdict(grant)}
        if json_schema is None:
            json_schema = self.schema
        explicit_timeout = timeout_sec is not None
        timeout_sec = self.timeout_sec if timeout_sec is None else timeout_sec
        if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)) or not math.isfinite(timeout_sec):
            raise ValueError("timeout_sec must be a finite number")
        if idle_timeout_sec is not None and (
            isinstance(idle_timeout_sec, bool)
            or not isinstance(idle_timeout_sec, (int, float))
            or not math.isfinite(idle_timeout_sec)
            or idle_timeout_sec < 0
        ):
            raise ValueError("idle_timeout_sec must be non-negative and finite")
        effective_idle = None if (idle_timeout_sec is None or idle_timeout_sec == 0) else float(idle_timeout_sec)
        if timeout_sec < 0 or (timeout_sec == 0 and effective_idle is None):
            raise ValueError("timeout_sec must be positive and finite")
        wall_timeout_sec = None if timeout_sec == 0 else float(timeout_sec)
        ephemeral = not persist_session and grant.effective_permission == "readonly" and self.name == "codex" and not session_id

        # A protocol probe and any safe CLI fallback share one caller deadline.
        started_mono = time.monotonic() if transport in ("auto", "protocol") else None
        proto_kind, proto_bin = self._native_protocol_kind(grant.effective_permission, transport=transport)
        proto_fallback_reason: str | None = None
        merged_env_policy = dict(env_policy)
        if self.env_allowlist and merged_env_policy.get("env_allowlist") is None:
            merged_env_policy["env_allowlist"] = (*RUNTIME_ENV, *self.env_allowlist)
        if proto_kind == "codex_app_server":
            from .codex_app_server import ProtocolStartupError, run_codex_app_server
            try:
                return run_codex_app_server(
                    binary=proto_bin,
                    started_mono=started_mono,
                    grant=grant,
                    prompt=prompt,
                    workdir=Path(workdir),
                    model=model or self.model,
                    effort=effort or "",
                    session_id=session_id or "",
                    force_sandbox=bool(force_sandbox),
                    json_schema=json_schema,
                    required_keys=required_keys,
                    wall_timeout_sec=wall_timeout_sec,
                    idle_timeout_sec=effective_idle,
                    persist_session=bool(persist_session),
                    max_tool_calls=max_tool_calls,
                    max_tokens=max_tokens,
                    cancel_event=cancel_event,
                    artifacts_dir=artifacts_dir,
                    on_progress=on_progress,
                    extra_env=extra_env,
                    dry_run=dry_run,
                    **merged_env_policy,
                )
            except ProtocolStartupError as exc:
                if transport == "protocol":
                    return {**_failure(f"codex_app_server startup failed: {exc}"), "transport": "codex_app_server", **asdict(grant)}
                proto_fallback_reason = f"codex_app_server: {exc}"
        elif proto_kind == "acp":
            from .acp import ACPStartupError, run_native_agy_acp
            try:
                return run_native_agy_acp(
                    binary=proto_bin,
                    started_mono=started_mono,
                    effective_permission=grant.effective_permission,
                    ceiling=grant.ceiling,
                    force_sandbox=bool(force_sandbox),
                    extra_env_allowlist=self.env_allowlist,
                    prompt=prompt,
                    workdir=Path(workdir),
                    model=model or self.model,
                    effort=effort or "",
                    session_id=session_id or "",
                    json_schema=json_schema,
                    required_keys=required_keys,
                    timeout_sec=0 if wall_timeout_sec is None else wall_timeout_sec,
                    idle_timeout_sec=effective_idle,
                    max_tool_calls=max_tool_calls,
                    max_tokens=max_tokens,
                    cancel_event=cancel_event,
                    artifacts_dir=artifacts_dir,
                    on_progress=on_progress,
                    extra_env=extra_env,
                    dry_run=dry_run,
                    **env_policy,
                )
            except ACPStartupError as exc:
                if transport == "protocol":
                    return {**_failure(f"acp startup failed: {exc}"), "transport": "acp", **asdict(grant)}
                proto_fallback_reason = f"acp: {exc}"
        elif transport == "protocol":
            return {**_failure(f"{self.name}: native protocol transport unavailable"), "transport": "protocol", **asdict(grant)}

        profile = profile or SimpleNamespace(
            model=model or self.model,
            effort=effort or "",
            binary=self.binary,
            timeout_sec=0 if wall_timeout_sec is None else timeout_sec,
            timeout_override=explicit_timeout,
            session_id=session_id or "",
            force_sandbox=bool(force_sandbox),
            persist_session=bool(persist_session),
            stream_events=bool(stream_events),
            ephemeral=bool(ephemeral),
            max_turns=max_turns,
            max_budget_usd=max_budget_usd,
        )
        if dry_run:
            preview = _prepare_dry_run(harness, profile, prompt, workdir, json_schema, extra_env=extra_env, **env_policy)
            preview["transport"] = "cli"
            preview["capabilities"] = {
                "streaming": self.supports_streaming(grant.effective_permission, stream_events=bool(stream_events), transport="cli"),
                "steer": False,
                "graceful_interrupt": False,
            }
            preview.update(asdict(grant))
            return preview
        result = _execute(
            harness, profile, prompt, workdir, json_schema, required_keys, cancel_event,
            extra_env=extra_env,
            harness_name=self.name,
            started_mono=started_mono,
            wall_timeout_sec=wall_timeout_sec,
            idle_timeout_sec=effective_idle,
            artifacts_dir=artifacts_dir,
            on_progress=on_progress,
            max_tool_calls=max_tool_calls,
            max_tokens=max_tokens,
            **env_policy,
        )
        result.setdefault("transport", "cli")
        if proto_fallback_reason:
            result["transport_fallback_reason"] = proto_fallback_reason[:240]
        result.update(asdict(grant))
        if result["ok"]:
            normalized = normalize_harness_output(
                self.name,
                raw=result["raw_output"],
                stdout_text=result["stdout_text"],
                stderr_text=result["stderr_text"],
                payload=result["payload"],
            )
            failure = normalized.pop("_failure", None)
            result.update(normalized)
            if failure is not None:
                result["ok"] = False
                result["error_code"], result["error"] = failure
            elif artifacts_dir is not None:
                try:
                    (artifacts_dir / "partial_response.txt").unlink(missing_ok=True)
                    result["partial_response_file"] = None
                except OSError:
                    pass
        elif result.get("stdout_text") or result.get("stderr_text"):
            normalized = normalize_harness_output(
                self.name,
                raw=result.get("raw_output", ""),
                stdout_text=result.get("stdout_text", ""),
                stderr_text=result.get("stderr_text", ""),
                payload=result.get("payload"),
            )
            failure = normalized.pop("_failure", None)
            for key in ("denied_actions", "usage", "session_id", "structured_output"):
                if normalized.get(key) and not result.get(key):
                    result[key] = normalized[key]
            # Preserve strict context hygiene: never flood parent context with partial response on timeout/cancel/budget.
            if (
                result.get("error_code") not in ("idle_timeout", "wall_timeout", "cancelled", "budget_exceeded")
                and not result.get("cancelled")
                and normalized.get("response")
                and not result.get("response")
            ):
                result["response"] = normalized["response"]
            if failure is not None and not result.get("error_code"):
                fail_code, fail_msg = failure
                result["error_code"] = fail_code
                if fail_code == "tool_permission_denied" and (
                    not result.get("error") or str(result.get("error")).startswith("exit ")
                ):
                    result["error"] = fail_msg
        if grant.effective_permission != "readonly" and result["ok"] and not result.get("session_id"):
            for line in result["stdout_text"].splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    session = event.get("session_id") or event.get("conversationId") or event.get("conversation_id")
                    if event.get("type") == "thread.started":
                        session = event.get("thread_id")
                    if isinstance(session, str) and session:
                        result["session_id"] = session
                        break
        if result.get("error_code") == "budget_exceeded":
            result.setdefault("budget_detected_at", "completion")
        result["resumable"] = bool(result.get("session_id")) and not ephemeral
        return result


def _merge_extra_env(run_env: dict[str, str], extra_env: dict[str, str] | None) -> dict[str, str]:
    if not extra_env:
        return run_env
    blocked = {"DCP_TOKEN", "GITHUB_TOKEN", "GH_TOKEN", os.getenv("DCP_TOKEN_ENV", "")}
    merged = dict(run_env)
    for k, v in extra_env.items():
        if k and k not in blocked and isinstance(v, str):
            merged[k] = v
    return merged


def _prepare_dry_run(
    harness, profile, prompt, workdir, schema, *,
    strip_env_prefixes=(), strip_env_keys=frozenset(), strip_env_values=frozenset(), env_allowlist=None,
    disable_dcp_config=False, extra_env=None,
):
    with tempfile.TemporaryDirectory(prefix="dcp-harness-dryrun-") as td:
        tmp = Path(td)
        schema_path = tmp / "schema.json"
        output_file = tmp / "output.json"
        schema_path.write_text(json.dumps(schema, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            invocation = harness.prepare_invocation(
                profile,
                prompt=prompt,
                schema=schema,
                workdir=workdir,
                temp_dir=tmp,
                schema_path=schema_path,
                output_file=output_file,
                settings_path=None,
            )
        except ValueError as exc:
            return _failure(str(exc))
        if env_allowlist is None and invocation.env is None and (
            disable_dcp_config or not (strip_env_keys or strip_env_prefixes or strip_env_values)
        ):
            env_allowlist = RUNTIME_ENV
        run_env = _build_sanitized_env(
            invocation.env, env_allowlist=env_allowlist,
            strip_env_prefixes=strip_env_prefixes,
            strip_env_keys=strip_env_keys,
            strip_env_values=strip_env_values,
        )
        if disable_dcp_config:
            run_env["DCP_CONFIG"] = os.devnull
        run_env = _merge_extra_env(run_env, extra_env)
        argv_preview = [("<prompt>" if part == prompt else part) for part in invocation.argv]
        return {
            "ok": True,
            "dry_run": True,
            "argv": argv_preview,
            "cwd": str(invocation.cwd),
            "env_keys": sorted(run_env.keys()),
            "stdin_present": invocation.stdin_text is not None,
            "elapsed_s": 0.0,
            "error": None,
        }


def _cancelled_result(started: float, *, stdout_text: str = "", stderr_text: str = "", extra: dict[str, Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False,
        "cancelled": True,
        "elapsed_s": round(time.time() - started, 2),
        "returncode": None,
        "stdout_text": stdout_text,
        "stderr_text": stderr_text,
        "raw_output": "",
        "response": "",
        "payload": None,
        "error_code": "cancelled",
        "error": "cancelled",
    }
    if extra:
        out.update(extra)
    return out


def _format_timeout_error(outcome: str, limit_sec: float | None, elapsed_s: float, progress: dict[str, Any]) -> str:
    limit_str = f"{int(limit_sec) if limit_sec is not None and float(limit_sec).is_integer() else limit_sec}s"
    events = progress.get("event_count", 0)
    last_summary = progress.get("last_event_summary") or ""
    if outcome == "idle_timeout":
        detail = f"idle timeout after {limit_str} (elapsed {elapsed_s}s, {events} events"
        if last_summary:
            detail += f", last: {last_summary}"
        return detail + ")"
    idle_s = progress.get("idle_s")
    if events and idle_s is not None:
        return f"timeout after {limit_str} (active {idle_s}s ago, {events} events)"
    return f"timeout after {limit_str}"


def _execute(harness, profile, prompt, workdir, schema, required_keys, cancel_event,
             strip_env_prefixes=(), strip_env_keys=frozenset(), strip_env_values=frozenset(), env_allowlist=None,
             disable_dcp_config=False, extra_env=None, *, harness_name: str | None = None,
             started_mono: float | None = None, wall_timeout_sec: float | None = None, idle_timeout_sec: float | None = None,
             artifacts_dir: Path | None = None, on_progress: Callable[[dict[str, Any]], None] | None = None,
             max_tool_calls: int | None = None, max_tokens: int | None = None):
    started = time.time()
    effective_name = harness_name or getattr(harness, "name", "harness")
    with tempfile.TemporaryDirectory(prefix="dcp-harness-") as td:
        tmp = Path(td)
        schema_path = tmp / "schema.json"
        output_file = tmp / "output.json"
        schema_path.write_text(json.dumps(schema, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            invocation = harness.prepare_invocation(
                profile,
                prompt=prompt,
                schema=schema,
                workdir=workdir,
                temp_dir=tmp,
                schema_path=schema_path,
                output_file=output_file,
                settings_path=None,
            )
        except ValueError as exc:
            return {
                "ok": False,
                "cancelled": False,
                "elapsed_s": round(time.time() - started, 2),
                "returncode": None,
                "stdout_text": "",
                "stderr_text": "",
                "raw_output": "",
                "payload": None,
                "error": f"cli_unavailable: {exc}"[:300],
            }

        cmd = list(invocation.argv)
        run_cwd = str(invocation.cwd)
        if env_allowlist is None and invocation.env is None and (
            disable_dcp_config or not (strip_env_keys or strip_env_prefixes or strip_env_values)
        ):
            env_allowlist = RUNTIME_ENV
        run_env = _build_sanitized_env(
            invocation.env, env_allowlist=env_allowlist,
            strip_env_prefixes=strip_env_prefixes,
            strip_env_keys=strip_env_keys,
            strip_env_values=strip_env_values,
        )
        if disable_dcp_config:
            run_env["DCP_CONFIG"] = os.devnull
        run_env = _merge_extra_env(run_env, extra_env)
        stdin_text = invocation.stdin_text

        effective_wall = wall_timeout_sec
        if effective_wall is None and profile.timeout_sec:
            effective_wall = float(profile.timeout_sec)
        if invocation.terminate_after_sec is not None:
            popen_wall: float | None = float(invocation.terminate_after_sec)
        elif effective_wall is not None:
            popen_wall = effective_wall if started_mono is not None else effective_wall + _SUBPROCESS_GRACE_SEC
        else:
            popen_wall = None

        stdout_text = ""
        stderr_text = ""
        returncode = 0
        stream_meta: dict[str, Any] = {}
        try:
            if invocation.request is not None:
                if cancel_event is not None and cancel_event.is_set():
                    return _cancelled_result(started)
                try:
                    stdout_text = invocation.request(run_env)
                except (TimeoutError, URLError) as exc:
                    if isinstance(exc, TimeoutError) or isinstance(exc.reason, TimeoutError):
                        limit = invocation.terminate_after_sec or effective_wall or profile.timeout_sec
                        return {
                            "ok": False,
                            "cancelled": False,
                            "elapsed_s": round(time.time() - started, 2),
                            "returncode": None,
                            "stdout_text": "",
                            "stderr_text": "",
                            "raw_output": "",
                            "response": "",
                            "payload": None,
                            "error_code": "wall_timeout",
                            "timeout_kind": "wall",
                            "error": f"timeout after {limit}s",
                            "uncertain": True,
                        }
                    raise
            else:
                caps = {"streaming": invocation.supports_streaming, "steer": False, "graceful_interrupt": False}
                if on_progress is not None:
                    try:
                        on_progress({"transport": "cli", "capabilities": caps})
                    except Exception:
                        pass
                tracker = StreamTracker(
                    effective_name,
                    artifacts_dir=artifacts_dir,
                    on_progress=on_progress,
                    max_tool_calls=max_tool_calls,
                    max_tokens=max_tokens,
                )
                active_limits = [v for v in (popen_wall, idle_timeout_sec) if v is not None and v > 0]
                grace = min(DEFAULT_TERMINATE_GRACE_SEC, max(0.2, min(active_limits))) if active_limits else DEFAULT_TERMINATE_GRACE_SEC
                stream_res = run_streaming_popen(
                    cmd,
                    run_cwd=run_cwd,
                    run_env=run_env,
                    stdin_text=stdin_text,
                    started_mono=started_mono,
                    wall_timeout_sec=popen_wall,
                    idle_timeout_sec=idle_timeout_sec,
                    supports_streaming=invocation.supports_streaming,
                    tracker=tracker,
                    cancel_event=cancel_event,
                    grace_sec=grace,
                    mock_grace_sec=_SUBPROCESS_GRACE_SEC,
                    popen_factory=subprocess.Popen,
                )
                stdout_text = stream_res.stdout_text
                stderr_text = stream_res.stderr_text
                stream_meta = {
                    "transport": "cli",
                    "capabilities": caps,
                    "session_id": stream_res.session_id,
                    "usage": stream_res.usage,
                    "progress": stream_res.progress,
                    "partial_response_preview": stream_res.partial_response_preview,
                    "events_file": stream_res.events_file,
                    "partial_response_file": stream_res.partial_response_file,
                }
                if stream_res.outcome == "cancelled":
                    return _cancelled_result(
                        started,
                        stdout_text=stdout_text,
                        stderr_text=stderr_text,
                        extra=stream_meta,
                    )
                if stream_res.outcome == "budget_exceeded":
                    return {
                        "ok": False,
                        "cancelled": False,
                        "elapsed_s": stream_res.elapsed_s,
                        "returncode": stream_res.returncode,
                        "stdout_text": stdout_text,
                        "stderr_text": stderr_text,
                        "raw_output": "",
                        "response": "",
                        "payload": None,
                        "error_code": "budget_exceeded",
                        "budget_detected_at": "completion" if stream_res.returncode is not None else "runtime",
                        "error": stream_res.budget_reason or "budget exceeded",
                        "uncertain": False,
                        **stream_meta,
                    }
                if stream_res.outcome in ("idle_timeout", "wall_timeout"):
                    timeout_kind = "idle" if stream_res.outcome == "idle_timeout" else "wall"
                    limit = stream_res.timeout_limit_sec
                    if timeout_kind == "wall" and invocation.terminate_after_sec is None and effective_wall is not None:
                        limit = effective_wall
                    return {
                        "ok": False,
                        "cancelled": False,
                        "elapsed_s": stream_res.elapsed_s,
                        "returncode": None,
                        "stdout_text": stdout_text,
                        "stderr_text": stderr_text,
                        "raw_output": "",
                        "response": "",
                        "payload": None,
                        "error_code": stream_res.outcome,
                        "timeout_kind": timeout_kind,
                        "error": _format_timeout_error(
                            stream_res.outcome, limit, stream_res.elapsed_s, stream_res.progress
                        ),
                        "uncertain": True,
                        **stream_meta,
                    }
                returncode = 0 if stream_res.returncode is None else stream_res.returncode
        except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            operation = "HTTP generation failed" if invocation.request is not None else "cli launch failed"
            return {
                "ok": False,
                "cancelled": False,
                "elapsed_s": round(time.time() - started, 2),
                "returncode": None,
                "stdout_text": "",
                "stderr_text": "",
                "raw_output": "",
                "payload": None,
                "error": f"{operation}: {type(exc).__name__}: {exc}"[:300],
            }

        elapsed = round(time.time() - started, 2)
        if returncode != 0:
            err_body = stderr_text.strip() or stdout_text.strip() or f"exit {returncode}"
            raw_err = err_body[-500:] if len(err_body) > 500 else err_body
            return {
                "ok": False,
                "cancelled": False,
                "elapsed_s": elapsed,
                "returncode": returncode,
                "stdout_text": stdout_text,
                "stderr_text": stderr_text,
                "raw_output": "",
                "payload": None,
                "error": raw_err,
                **stream_meta,
            }

        raw = harness.extract_output(
            profile,
            stdout_text=stdout_text,
            stderr_text=stderr_text,
            output_file=invocation.output_file,
        )
        try:
            payload = (extract_structured_json_for_schema(raw, required_keys=required_keys or schema.get("required", ()))
                       if schema is not None else raw)
        except Exception as exc:
            return {
                "ok": False,
                "cancelled": False,
                "elapsed_s": elapsed,
                "returncode": returncode,
                "stdout_text": stdout_text,
                "stderr_text": stderr_text,
                "raw_output": raw,
                "payload": None,
                "error": f"invalid JSON output: {exc}",
                "parse_error": str(exc),
                **stream_meta,
            }
        return {
            "ok": True,
            "cancelled": False,
            "elapsed_s": elapsed,
            "returncode": returncode,
            "stdout_text": stdout_text,
            "stderr_text": stderr_text,
            "raw_output": raw,
            "payload": payload,
            "error": None,
            **stream_meta,
        }
