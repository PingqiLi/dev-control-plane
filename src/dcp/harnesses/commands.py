"""Argument-vector headless and wake drivers. Template values are never shell evaluated."""

from dataclasses import replace
import json
import os
import shlex
import socket
import subprocess
from urllib import request
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

from ..core.harness_policy import SESSION_ADDRESS
from .builtins import GenericHarnessAdapter, _invoke
from .headless import PreparedReviewerInvocation, RUNTIME_ENV
from .http_llm import _NoRedirect
from .permissions import AGY_WORKSPACE_DEV_SETTINGS
from .protocol import CAP_EXTERNAL_QUEUE, CAP_HOOK_ONLY, CAP_OBSERVED_WAKE, WakeAttemptResult, format_fixed_wake_prompt

BASE_ENV = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT")


def command_parts(template):
    return shlex.split(template) if isinstance(template, str) else template


class CommandInvocation:
    def __init__(self, name, template, env_allowlist=(), *, model=""):
        self.name = name
        self.template = command_parts(template)
        self.env_allowlist = (*BASE_ENV, *env_allowlist)
        self.model = model

    def _argv(self, values, **_):
        return [part.format_map(values) for part in self.template]

    def prepare_invocation(self, profile, *, prompt, schema, workdir, schema_path, output_file, temp_dir=None, **_):
        values = dict(prompt=prompt, model=profile.model or self.model, effort=profile.effort,
                      workdir=str(workdir), json_schema=json.dumps(schema), schema_path=str(schema_path),
                      output_file=str(output_file), timeout_sec=profile.timeout_sec)
        argv = self._argv(values, temp_dir=temp_dir, schema=schema)
        if profile.binary:
            argv[0] = profile.binary
        if not argv[0]:
            raise ValueError(f"configure a command for {self.name} or supply an explicit binary")
        env = {k: os.environ[k] for k in self.env_allowlist if k in os.environ}
        return PreparedReviewerInvocation(tuple(argv), workdir, env=env, output_file=output_file,
                                          stdin_text=None if any("{prompt}" in p for p in self.template) else prompt,
                                          terminate_after_sec=profile.timeout_sec)

    def extract_output(self, profile, *, stdout_text, output_file, **_):
        if output_file and output_file.exists():
            return output_file.read_text(encoding="utf-8")
        return stdout_text


class WorkspaceInvocation(CommandInvocation):
    """Native worker templates need optional model/schema flags and per-run settings."""

    def __init__(self, preset, *, full=False, env_allowlist=()):
        from .builtins import resolve_codex_binary

        template = preset.full_cmd if full else preset.write_cmd
        if preset.name == "codex":
            template = (resolve_codex_binary() or "codex", *template[1:])
        super().__init__(preset.name, template, (*RUNTIME_ENV, *env_allowlist))

    def _argv(self, values, *, temp_dir, schema):
        if "{settings_path}" in self.template:
            settings = temp_dir / "agy_workspace_dev_settings.json"
            settings.write_text(json.dumps(AGY_WORKSPACE_DEV_SETTINGS, indent=2), encoding="utf-8")
            values["settings_path"] = str(settings)
        argv = super()._argv(values)
        options = ["--model", values["model"]] if values["model"] else []
        if schema is not None:
            if self.name == "codex":
                options.extend(["--output-schema", values["schema_path"], "-o", values["output_file"]])
            elif self.name == "claude-code":
                options.extend(["--json-schema", values["json_schema"]])
            else:
                options.extend(["--json-schema", values["schema_path"]])
        if self.name != "antigravity" and values["prompt"].startswith("-"):
            options.append("--")
        position = self.template.index("--print-timeout") if self.name == "antigravity" else -1
        argv[position:position] = options
        return argv


class ExternalWake(GenericHarnessAdapter):
    def __init__(self, name, config):
        super().__init__(name)
        self.config = config
        self.capability = config.get("wake_mode", CAP_EXTERNAL_QUEUE)
        # A matching sender environment cannot establish that an external driver serves the session.
        self.allow_env_session_fallback = self.capability == CAP_HOOK_ONLY

    def _wake_env(self):
        keys = (*BASE_ENV, "TMUX", "TMUX_TMPDIR", *self.config.get("env_allowlist", ()))
        return {k: os.environ[k] for k in keys if k in os.environ}

    def owns_local_session(self, target_thread: str) -> bool:
        if not isinstance(target_thread, str) or not SESSION_ADDRESS.fullmatch(target_thread):
            return False
        driver = self.config.get("wake_driver", "command")
        if driver == "webhook":
            return bool(self.config.get("wake_url"))
        if driver == "tmux":
            argv = ["tmux", "display-message", "-p", "-t", target_thread, "#{pane_id}"]
        elif driver == "command" and self.config.get("wake_cmd"):
            check = self.config.get("session_check_cmd")
            if not check:
                return True
            argv = [part.format(thread=target_thread, session_id=target_thread) for part in command_parts(check)]
        else:
            return False
        try:
            probe = subprocess.run(argv, env=self._wake_env(), stdin=subprocess.DEVNULL,
                                   capture_output=True, timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return probe.returncode == 0 and (driver != "tmux" or bool(probe.stdout.strip()))

    def deliver_wake(self, target_thread, ref, *, timeout_seconds=15, allow_headless_resume=False):
        if self.capability == CAP_HOOK_ONLY:
            return super().deliver_wake(target_thread, ref)
        prompt = format_fixed_wake_prompt(ref)
        driver = self.config.get("wake_driver", "command")
        fields = dict(thread=target_thread, session_id=target_thread, prompt=prompt,
                      project_id=ref.project_id, message_id=ref.message_id)
        if driver == "webhook":
            url = self.config["wake_url"]
            if urlsplit(url).scheme not in ("http", "https"):
                return WakeAttemptResult("failed", "Invalid webhook URL", capability=self.capability)
            req = request.Request(url, method="POST", data=json.dumps(fields).encode(),
                                  headers={"Content-Type": "application/json"})
            try:
                with request.build_opener(_NoRedirect()).open(req, timeout=timeout_seconds) as response:
                    receipt = response.read(8192) if self.capability == CAP_OBSERVED_WAKE else b""
            except HTTPError as exc:
                exc.close()
                return WakeAttemptResult("failed", f"Webhook returned HTTP {exc.code}", capability=self.capability)
            except OSError as exc:
                cause = exc.reason if isinstance(exc, URLError) else exc
                # A lost response can follow acceptance. Only known connection failures are replayable.
                outcome = "failed" if isinstance(cause, (ConnectionRefusedError, socket.gaierror)) else "uncertain"
                return WakeAttemptResult(outcome, type(cause).__name__, capability=self.capability)
            result = WakeAttemptResult("wake_enqueued", "Webhook accepted", capability=self.capability)
            return self._receipt(result, receipt, ref)
        if not isinstance(target_thread, str) or not SESSION_ADDRESS.fullmatch(target_thread):
            return WakeAttemptResult("failed", "Invalid session address", capability=self.capability)
        if driver == "tmux":
            # Literal send-keys uses one targeted invocation. Enter is a key name.
            argv = ["tmux", "send-keys", "-t", target_thread, "-l", "--", prompt,
                    ";", "send-keys", "-t", target_thread, "Enter"]
        else:
            argv = [part.format_map(fields) for part in command_parts(self.config["wake_cmd"])]
        result, stdout = _invoke(argv, timeout_seconds, env=self._wake_env())
        return self._receipt(replace(result, capability=self.capability), stdout, ref)

    def _receipt(self, result, raw, ref):
        if self.capability != CAP_OBSERVED_WAKE or result.outcome != "wake_enqueued":
            return result
        try:
            receipt = json.loads(raw)
        except ValueError:
            return result
        if (isinstance(receipt, dict) and receipt.get("message_id") == ref.message_id
                and receipt.get("turn_started") is True):
            return WakeAttemptResult("turn_started", "Driver confirmed message", capability=self.capability)
        return result


class ClaudeInvocation(CommandInvocation):
    def __init__(self):
        from .presets import PRESETS

        preset = PRESETS["claude-code"]
        super().__init__(preset.name, preset.readonly_cmd, preset.env_allowlist)

    def prepare_invocation(self, profile, *, prompt, schema, **kwargs):
        invocation = super().prepare_invocation(profile, prompt=prompt, schema=schema, **kwargs)
        argv = list(invocation.argv)
        if profile.model:
            argv.extend(["--model", profile.model])
        if schema:
            argv.extend(["--json-schema", json.dumps(schema)])
        return replace(invocation, argv=tuple(argv))
