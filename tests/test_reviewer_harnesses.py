"""Tests for the minimal pluggable ReviewerHarness interface and registry."""

from __future__ import annotations

import json
import stat
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from dcp.executors import (
    PreparedReviewerInvocation,
    ReviewerHarness,
    ReviewerHarnessRegistry,
    ReviewerProfile,
    acceptance_batch_policy,
    build_reviewer_command,
    resolve_reviewer_profiles,
)
from dcp.executors.acceptance_reviewer import _run_reviewer_profile_impl, is_reviewer_infra_error


def _make_executable_script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def test_builtin_harnesses_and_profile_roundtrip(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / "harnesses.toml"
    config.write_text('[harnesses.codex]\nbinary = "/usr/local/bin/codex"\n')
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(config))
    reg = ReviewerHarnessRegistry(load_builtins=True)
    assert reg.list_names() == ["antigravity", "claude-code", "codex", "generic", "http_llm"]
    assert reg.has("agy") is True
    assert reg.has("codex") is True
    assert reg.has("unknown-cli") is False

    pol = acceptance_batch_policy({})
    assert pol["available_harnesses"] == ["antigravity", "claude-code", "codex", "generic", "http_llm"]

    std = ReviewerProfile("claude_opus_high", "antigravity", "claude-opus-5-5-high", "high", family="claude")
    assert set(std.to_dict().keys()) == {"id", "cli", "model", "effort", "family", "timeout_sec"}
    assert ReviewerProfile.from_dict("claude_opus_high", std.to_dict(), registry=reg) == std

    # A stored profile cannot override the machine-local binary.
    with_bin = ReviewerProfile.from_dict(
        "codex_custom",
        {"harness": "codex", "model": "gpt-6.2-astra", "binary": "/ignored/from/old-profile"},
        registry=reg,
    )
    assert with_bin is not None
    assert with_bin.cli == "codex"
    assert with_bin.binary == "/usr/local/bin/codex"
    assert ReviewerProfile.from_dict("codex_custom", with_bin.to_dict(), registry=reg) == with_bin

    cmd = build_reviewer_command(
        with_bin,
        prompt="audit",
        schema_path=tmp_path / "schema.json",
        workdir=tmp_path,
        output_file=tmp_path / "out.json",
        registry=reg,
    )
    assert cmd[0] == "/usr/local/bin/codex"
    assert cmd[-1] == "audit"


def test_register_custom_harness_and_execute_end_to_end(tmp_path: Path) -> None:
    script = _make_executable_script(
        tmp_path / "fake_new_harness.py",
        """
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
out_path = Path(args[args.index("--out") + 1])
schema_path = Path(args[args.index("--schema") + 1])
assert schema_path.is_file()
assert "VERIFY_ME" in sys.stdin.read()
assert os.environ.get("REVIEW_HARNESS_ENV") == "ok"

out_path.write_text(json.dumps({
    "results": [{
        "task_id": "T-new",
        "verdict": "pass",
        "summary": "new harness verified",
        "findings": [],
        "questions": [],
    }],
    "out_of_scope_proposals": [],
}), encoding="utf-8")
""",
    )

    class _SampleHarness:
        name = "my-cli"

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
            return PreparedReviewerInvocation(
                argv=(
                    profile.binary or str(script),
                    "--model",
                    profile.model,
                    "--schema",
                    str(schema_path),
                    "--out",
                    str(output_file),
                ),
                cwd=workdir,
                env={**os.environ, "REVIEW_HARNESS_ENV": "ok"},
                stdin_text=prompt,
                output_file=output_file,
            )

        def extract_output(
            self,
            profile: Any,
            *,
            stdout_text: str,
            stderr_text: str,
            output_file: Path | None,
        ) -> str:
            return output_file.read_text(encoding="utf-8") if (output_file and output_file.exists()) else stdout_text

    import os

    harness = _SampleHarness()
    assert isinstance(harness, ReviewerHarness)

    reg = ReviewerHarnessRegistry(load_builtins=True)
    reg.register(harness)
    assert "my-cli" in reg.list_names()

    profiles = resolve_reviewer_profiles(
        {
            "review": {"post_land": {
                "reviewers": {
                    "my_model_high": {
                        "harness": "my-cli",
                        "model": "new-model-v1",
                        "family": "customfam",
                    }
                }
            }}
        },
        registry=reg,
    )
    assert "my_model_high" in profiles
    prof = profiles["my_model_high"]

    # Both synchronous and cancellable Popen paths work cleanly with stdin + env + output_file
    for cancel_ev in (None, threading.Event()):
        res = _run_reviewer_profile_impl(
            prof,
            prompt="please VERIFY_ME",
            workdir=tmp_path,
            cancel_event=cancel_ev,
            registry=reg,
        )
        assert res["ok"] is True, res
        assert res["payload"]["results"][0]["task_id"] == "T-new"
        assert res["payload"]["results"][0]["verdict"] == "pass"


def test_unregistered_harness_rejected_cleanly(tmp_path: Path) -> None:
    reg = ReviewerHarnessRegistry(load_builtins=True)
    profs = resolve_reviewer_profiles(
        {"review": {"post_land": {"reviewers": {"bad": {"cli": "not-registered", "model": "m1"}}}}},
        registry=reg,
    )
    assert "bad" not in profs

    bad_prof = ReviewerProfile("bad", "not-registered", "m1", "high")
    with pytest.raises(ValueError, match="unsupported reviewer cli"):
        build_reviewer_command(
            bad_prof,
            prompt="p",
            schema_path=tmp_path / "s.json",
            workdir=tmp_path,
            output_file=tmp_path / "o.json",
            registry=reg,
        )
    run = _run_reviewer_profile_impl(bad_prof, prompt="p", workdir=tmp_path, registry=reg)
    assert run["ok"] is False
    assert run["error_info"]["category"] == "cli_unavailable"
    assert is_reviewer_infra_error(run) is True


def test_run_readonly_harness_json_custom_schema_and_env_stripping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dcp.executors.reviewer_harnesses import run_readonly_harness_json

    monkeypatch.setenv("DCP_TOKEN", "top-secret-write-token")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("CUSTOM_OP_SECRET", "exact-secret-val-999")
    monkeypatch.setenv("SAFE_KEEP_VAR", "visible")

    script = _make_executable_script(
        tmp_path / "fake_patrol_cli.py",
        """
import json, os, sys
from pathlib import Path

assert "DCP_TOKEN" not in os.environ, "DCP_TOKEN leaked!"
assert "GITHUB_TOKEN" not in os.environ, "GITHUB_TOKEN leaked!"
assert "CUSTOM_OP_SECRET" not in os.environ, "CUSTOM_OP_SECRET leaked!"
assert os.environ.get("SAFE_KEEP_VAR") == "visible"

args = sys.argv[1:]
assert "--skip-git-repo-check" in args
out_path = Path(args[args.index("-o") + 1])
out_path.write_text(json.dumps({
    "summary": "all clear",
    "items": [],
}), encoding="utf-8")
""",
    )
    reg = ReviewerHarnessRegistry(load_builtins=True)
    prof = ReviewerProfile("patrol_codex", "codex", "gpt-6.2-astra", "high", binary=str(script))
    res = run_readonly_harness_json(
        prof,
        prompt="analyze dossier",
        schema={"type": "object", "required": ["summary", "items"]},
        workdir=tmp_path,
        required_keys=frozenset({"summary", "items"}),
        registry=reg,
        strip_env_prefixes=("DCP_",),
        strip_env_keys=frozenset({"GITHUB_TOKEN"}),
        strip_env_values=frozenset({"exact-secret-val-999"}),
    )
    assert res["ok"] is True, res
    assert res["payload"] == {"summary": "all clear", "items": []}
