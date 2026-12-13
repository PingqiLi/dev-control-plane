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
        effective_prompt = (
            prompt if "<communication_style>" in prompt else f"{prompt.rstrip()}\n\n{AGY_REVIEW_STYLE_PROMPT}\n"
        )
        cmd: list[str] = [binary, "--sandbox", "--disable-slash-commands"]
        if eff_settings is not None:
            cmd.extend(["--settings", str(eff_settings)])
        if profile.model:
            cmd.extend(["--model", profile.model])
        if profile.effort and not profile.model.lower().endswith(f"-{profile.effort.lower()}"):
            cmd.extend(["--effort", profile.effort])
        cmd.extend(["--output-format", "json"])
        if schema is not None:
            cmd.extend(["--json-schema", str(schema_path)])
        cmd.extend(["--print-timeout", f"{profile.timeout_sec}s", "--print", effective_prompt])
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
        cmd_parts: list[str] = [
            binary,
            "exec",
            "--sandbox",
            "read-only",
            "--ephemeral",
        ]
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
        # Codex has no --print-timeout. The supervisor sends TERM at the
        # effective reviewer timeout and reserves its outer grace for cleanup.
        return PreparedReviewerInvocation(
            argv=tuple(cmd_parts), cwd=workdir, output_file=output_file, terminate_after_sec=profile.timeout_sec,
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


class HeadlessRunner:
    def __init__(self, reviewer, writer=None, *, name=None, full_writer=None, max_permission=DEFAULT_MAX_PERMISSION,
                 model="", schema=None, timeout_sec=600, binary=""):
        self.name = name or getattr(reviewer or writer or full_writer, "name", "harness")
        self.max_permission = max_permission
        self.binary = binary
        self.model = model
        self.schema = schema
        self.timeout_sec = timeout_sec
        self.reviewer = reviewer
        self.writer = writer
        self.full_writer = full_writer

    def run(self, *, mode="readonly", permission: str | None = None, clamp_permission: bool = False,
            prompt, workdir, json_schema=None, timeout_sec=None, profile=None, required_keys=(),
            cancel_event=None, model=None, **env_policy):
        grant = resolve_permission(mode if permission is None else permission, ceiling=self.max_permission,
                                   clamp=clamp_permission, harness=self.name)
        harness = {"readonly": self.reviewer, "workspace_dev": self.writer,
                   "workspace_full": self.full_writer}[grant.effective_permission]
        if harness is None:
            return {**_failure(f"{self.name}: {grant.effective_permission} unavailable"), **asdict(grant)}
        if json_schema is None:
            json_schema = self.schema
        timeout_sec = self.timeout_sec if timeout_sec is None else timeout_sec
        if not isinstance(timeout_sec, (int, float)) or not math.isfinite(timeout_sec) or timeout_sec <= 0:
            raise ValueError("timeout_sec must be positive and finite")
        profile = profile or SimpleNamespace(model=model or self.model, effort="", binary=self.binary, timeout_sec=timeout_sec)
        result = _execute(harness, profile, prompt, workdir, json_schema, required_keys, cancel_event, **env_policy)
        result.update(asdict(grant))
        if grant.effective_permission != "readonly" and result["ok"]:
            # Codex emits JSONL thread.started, while print-mode hosts return a JSON envelope.
            for line in result["stdout_text"].splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    session = event.get("session_id") or event.get("conversationId")
                    if event.get("type") == "thread.started":
                        session = event.get("thread_id")
                    if isinstance(session, str) and session:
                        result["session_id"] = session
                        break
        return result


def _execute(harness, profile, prompt, workdir, schema, required_keys, cancel_event,
             strip_env_prefixes=(), strip_env_keys=frozenset(), strip_env_values=frozenset(), env_allowlist=None,
             disable_dcp_config=False):
    started = time.time()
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
        stdin_text = invocation.stdin_text
        hard_timeout = profile.timeout_sec + _SUBPROCESS_GRACE_SEC
        stdout_text = ""
        stderr_text = ""
        returncode = 0
        try:
            if invocation.request is not None:
                try:
                    stdout_text = invocation.request(run_env)
                except (TimeoutError, URLError) as exc:
                    if isinstance(exc, TimeoutError) or isinstance(exc.reason, TimeoutError):
                        raise subprocess.TimeoutExpired("HTTP request", invocation.terminate_after_sec or profile.timeout_sec) from exc
                    raise
            elif cancel_event is None and invocation.terminate_after_sec is None:
                run_kwargs: dict[str, Any] = {
                    "cwd": run_cwd,
                    "text": True,
                    "capture_output": True,
                    "timeout": hard_timeout,
                    "check": False,
                }
                if run_env is not None:
                    run_kwargs["env"] = run_env
                if stdin_text is not None:
                    run_kwargs["input"] = stdin_text
                else:
                    run_kwargs["stdin"] = subprocess.DEVNULL
                proc = subprocess.run(cmd, **run_kwargs)
                stdout_text = proc.stdout or ""
                stderr_text = proc.stderr or ""
                returncode = proc.returncode
            else:
                popen_kwargs: dict[str, Any] = {
                    "cwd": run_cwd,
                    "stdin": subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.PIPE,
                    "text": True,
                }
                if run_env is not None:
                    popen_kwargs["env"] = run_env
                popen = subprocess.Popen(cmd, **popen_kwargs)
                pending_stdin: str | None = stdin_text
                launched = time.monotonic()
                deadline = launched + hard_timeout
                terminate_at = launched + invocation.terminate_after_sec if invocation.terminate_after_sec is not None else None
                timed_out = False
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        try:
                            popen.terminate()
                            popen.wait(timeout=3.0)
                        except Exception:
                            try:
                                popen.kill()
                                popen.wait(timeout=2.0)
                            except Exception:
                                pass
                        return {
                            "ok": False,
                            "cancelled": True,
                            "elapsed_s": round(time.time() - started, 2),
                            "returncode": None,
                            "stdout_text": stdout_text,
                            "stderr_text": stderr_text,
                            "raw_output": "",
                            "payload": None,
                            "error": "cancelled",
                        }
                    now = time.monotonic()
                    if terminate_at is not None and now >= terminate_at:
                        popen.terminate()
                        timed_out = True
                        terminate_at = None
                    rem = (terminate_at if terminate_at is not None else deadline) - now
                    if rem <= 0:
                        try:
                            popen.kill()
                        except Exception:
                            pass
                        try:
                            popen.communicate(timeout=2.0)
                        except Exception:
                            pass
                        raise subprocess.TimeoutExpired(cmd=cmd, timeout=hard_timeout)
                    try:
                        chunk_in = pending_stdin
                        pending_stdin = None
                        wait_for = min(0.25, rem) if cancel_event is not None else rem
                        stdout_text, stderr_text = popen.communicate(input=chunk_in, timeout=wait_for)
                        returncode = popen.returncode
                        break
                    except subprocess.TimeoutExpired:
                        continue
                if timed_out:
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=profile.timeout_sec)
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False,
                "cancelled": False,
                "elapsed_s": round(time.time() - started, 2),
                "returncode": None,
                "stdout_text": stdout_text,
                "stderr_text": stderr_text,
                "raw_output": "",
                "payload": None,
                "error": f"timeout after {exc.timeout}s",
                "uncertain": True,
            }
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
        }
