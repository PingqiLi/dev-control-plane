"""Tests for compaction-resilient workspace guard hooks, runtime fingerprint recovery & dirty-mirror stall alerts."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from dcp.cli import main as cli_main
from dcp.cli.guard_session import (
    DEFAULT_DIRTY_STALL_WARN_SKIPS,
    evaluate_guard_watch,
    record_post_compact,
)
from dcp.cli.workspace_guard import (
    evaluate_session_start,
    evaluate_task_watch,
    inspect_mirrors_health,
    install_hooks,
    register_local_mirror,
    run_doctor,
    sync_mirrors,
)
from test_workspace_guard import _git, _init_canonical_and_mirror, _push_commit


def _setup_stale_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mirrors_file = tmp_path / "local_mirrors.json"
    state_dir = tmp_path / "state"
    monkeypatch.setenv("DCP_MIRRORS_FILE", str(mirrors_file))
    monkeypatch.setenv("DCP_STATE_DIR", str(state_dir))

    _, mirror, pusher = _init_canonical_and_mirror(
        tmp_path, "proj", agents_content="# AGENTS v1\ndefault-subagent=model-v1\n"
    )
    register_local_mirror("proj", mirror, registry_path=mirrors_file)

    stale_wt = tmp_path / "stale-wt"
    _git(mirror, "worktree", "add", "--detach", str(stale_wt), "HEAD")

    _push_commit(
        pusher,
        "AGENTS.md",
        "# AGENTS v2\ndefault-subagent=model-v2\n",
        "upgrade subagent model to v2",
    )
    _git(mirror, "fetch", "--quiet", "canonical-local", "main")
    return mirrors_file, state_dir, mirror, pusher, stale_wt


def test_session_start_matcher_upgrade_preserves_custom_and_doctor_warns_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DCP_STATE_DIR", str(tmp_path / "state"))
    mirrors_file = tmp_path / "mirrors.json"
    _, mirror, _ = _init_canonical_and_mirror(tmp_path, "p1")
    register_local_mirror("p1", mirror, registry_path=mirrors_file)

    codex_hooks = tmp_path / "codex" / "hooks.json"
    codex_hooks.parent.mkdir(parents=True)
    codex_hooks.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [
                        {
                            "matcher": "startup|resume|clear",
                            "hooks": [{"type": "command", "command": "/usr/local/bin/dcp hook session-start --host codex", "timeout": 5}],
                        }
                    ]
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    codex_toml = tmp_path / "codex" / "config.toml"
    codex_toml.write_text(
        f'[hooks.state."{codex_hooks}:session_start:0:0"]\ntrusted_hash = "sha256:legacy"\n',
        encoding="utf-8",
    )

    doc_legacy = run_doctor(
        registry_path=mirrors_file,
        antigravity_config=tmp_path / "agy.json",
        codex_hooks_config=codex_hooks,
        codex_toml_config=codex_toml,
        claude_config=tmp_path / "claude.json",
        platform_override="darwin",
        launch_agents_dir=tmp_path / "LaunchAgents",
        check_runtime=False,
    )
    assert doc_legacy["hooks"]["codex"]["covers_compact"] is False
    assert any("does not include 'compact'" in w for w in doc_legacy["warnings"])
    assert any("PostCompact guard hook is missing" in w for w in doc_legacy["warnings"])
    assert any("SubagentStart guard hook is missing" in w for w in doc_legacy["warnings"])
    assert any("UserPromptSubmit guard hook is missing" in w for w in doc_legacy["warnings"])

    res = install_hooks(
        hosts=["codex"],
        dcp_bin="/usr/local/bin/dcp",
        codex_hooks_config=codex_hooks,
        codex_toml_config=codex_toml,
    )
    assert res["results"][0]["changed"] is True
    assert res["results"][0]["covers_compact"] is True
    data = json.loads(codex_hooks.read_text(encoding="utf-8"))["hooks"]
    assert data["SessionStart"][0]["matcher"] == "startup|resume|clear|compact|fork"
    assert data["PostCompact"][0]["hooks"][0]["command"].endswith("hook post-compact --host codex")
    assert data["UserPromptSubmit"][0]["hooks"][0]["command"].endswith("hook guard-watch --host codex")
    assert data["SubagentStart"][0]["hooks"][0]["command"].endswith("hook session-start --host codex")


def test_post_compact_and_pre_tool_use_reinject_without_claim_and_are_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirrors_file, _, _, _, stale_wt = _setup_stale_workspace(tmp_path, monkeypatch)

    # 1. Initial SessionStart injects v2 and records session fingerprint
    ss_payload = {
        "hook_event_name": "SessionStart",
        "source": "startup",
        "session_id": "sess-compact-1",
        "cwd": str(stale_wt),
    }
    ss_out = evaluate_session_start(ss_payload, host="codex", mirrors_path=mirrors_file)
    assert "model-v2" in ss_out["hookSpecificOutput"]["additionalContext"]

    # 2. Immediate PreToolUse (task-watch, even with NO dcp-claim.json!) is silent (idempotent)
    tool_payload = {
        "hook_event_name": "PreToolUse",
        "session_id": "sess-compact-1",
        "cwd": str(stale_wt),
        "tool_name": "exec_command",
    }
    assert evaluate_task_watch(tool_payload, host="codex", mirrors_path=mirrors_file, cache_seconds=15) == {}

    # 3. PostCompact bumps compaction epoch -> next PreToolUse bypasses 15s cache and re-injects once!
    pc_payload = {
        "hook_event_name": "PostCompact",
        "session_id": "sess-compact-1",
        "cwd": str(stale_wt),
        "trigger": "auto",
    }
    assert record_post_compact(pc_payload, host="codex") == {}

    re_out = evaluate_task_watch(tool_payload, host="codex", mirrors_path=mirrors_file, cache_seconds=15)
    assert re_out["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    ctx = re_out["hookSpecificOutput"]["additionalContext"]
    assert "上下文已压缩" in ctx and "model-v2" in ctx

    # 4. Subsequent PreToolUse and UserPromptSubmit are silent again (no duplicate spam)
    assert evaluate_task_watch(tool_payload, host="codex", mirrors_path=mirrors_file, cache_seconds=0) == {}
    prompt_payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "sess-compact-1",
        "cwd": str(stale_wt),
    }
    assert evaluate_guard_watch(prompt_payload, host="codex", mirrors_path=mirrors_file, cache_seconds=0) == {}


def test_session_start_compact_source_suppresses_duplicate_runtime_reinject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirrors_file, _, _, _, stale_wt = _setup_stale_workspace(tmp_path, monkeypatch)

    record_post_compact({"hook_event_name": "PostCompact", "session_id": "sess-2", "cwd": str(stale_wt)}, host="codex")
    ss_compact = evaluate_session_start(
        {"hook_event_name": "SessionStart", "source": "compact", "session_id": "sess-2", "cwd": str(stale_wt)},
        host="codex",
        mirrors_path=mirrors_file,
    )
    assert ss_compact["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "model-v2" in ss_compact["hookSpecificOutput"]["additionalContext"]

    # After SessionStart(compact) delivered the update, UserPromptSubmit & PreToolUse must NOT duplicate it.
    assert (
        evaluate_guard_watch(
            {"hook_event_name": "UserPromptSubmit", "session_id": "sess-2", "cwd": str(stale_wt)},
            host="codex",
            mirrors_path=mirrors_file,
            cache_seconds=0,
        )
        == {}
    )
    assert (
        evaluate_task_watch(
            {"hook_event_name": "PreToolUse", "session_id": "sess-2", "cwd": str(stale_wt)},
            host="codex",
            mirrors_path=mirrors_file,
            cache_seconds=0,
        )
        == {}
    )


def test_transcript_fallback_detects_compaction_without_post_compact_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirrors_file, _, _, _, stale_wt = _setup_stale_workspace(tmp_path, monkeypatch)
    transcript = tmp_path / "rollout.jsonl"
    # Historical compaction prior to session start must NOT re-trigger
    transcript.write_text('{"type":"compacted","payload":{}}\n', encoding="utf-8")

    evaluate_session_start(
        {
            "hook_event_name": "SessionStart",
            "source": "resume",
            "session_id": "sess-tr",
            "cwd": str(stale_wt),
            "transcript_path": str(transcript),
        },
        host="codex",
        mirrors_path=mirrors_file,
    )
    prompt_payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "sess-tr",
        "cwd": str(stale_wt),
        "transcript_path": str(transcript),
    }
    assert evaluate_guard_watch(prompt_payload, host="codex", mirrors_path=mirrors_file, cache_seconds=15) == {}

    # Append a new compaction record to rollout (simulating compaction without PostCompact hook)
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write('{"type":"response_item","payload":{}}\n{"type":"compacted","payload":{"replacement_history":[]}}\n')

    # UserPromptSubmit bypasses throttle and detects the new compaction via bounded delta scan
    re_out = evaluate_guard_watch(prompt_payload, host="codex", mirrors_path=mirrors_file, cache_seconds=15)
    assert re_out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "上下文已压缩" in re_out["hookSpecificOutput"]["additionalContext"]
    assert "model-v2" in re_out["hookSpecificOutput"]["additionalContext"]

    # Next check is silent again
    assert evaluate_guard_watch(prompt_payload, host="codex", mirrors_path=mirrors_file, cache_seconds=0) == {}


def test_mid_session_canonical_guard_update_reinjects_once_and_ignores_unrelated_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirrors_file, _, mirror, pusher, stale_wt = _setup_stale_workspace(tmp_path, monkeypatch)

    evaluate_session_start(
        {"hook_event_name": "SessionStart", "source": "startup", "session_id": "sess-mid", "cwd": str(stale_wt)},
        host="codex",
        mirrors_path=mirrors_file,
    )
    prompt_payload = {"hook_event_name": "UserPromptSubmit", "session_id": "sess-mid", "cwd": str(stale_wt)}

    # Unrelated commit on canonical main does NOT change AGENTS.md -> silent!
    _push_commit(pusher, "README.md", "unrelated edit\n", "unrelated doc commit")
    _git(mirror, "fetch", "--quiet", "canonical-local", "main")
    assert evaluate_guard_watch(prompt_payload, host="codex", mirrors_path=mirrors_file, cache_seconds=0) == {}

    # Updating AGENTS.md on canonical main -> UserPromptSubmit re-injects v3 exactly once!
    _push_commit(pusher, "AGENTS.md", "# AGENTS v3\ndefault-subagent=model-v3\n", "upgrade to v3")
    _git(mirror, "fetch", "--quiet", "canonical-local", "main")
    out = evaluate_guard_watch(prompt_payload, host="codex", mirrors_path=mirrors_file, cache_seconds=0)
    assert "主干权威规约" in out["hookSpecificOutput"]["additionalContext"]
    assert "model-v3" in out["hookSpecificOutput"]["additionalContext"]
    assert evaluate_guard_watch(prompt_payload, host="codex", mirrors_path=mirrors_file, cache_seconds=0) == {}


def test_subagent_start_uses_subagent_event_name_and_isolates_parent_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirrors_file, _, _, _, stale_wt = _setup_stale_workspace(tmp_path, monkeypatch)

    # Parent compacts; before parent runs again, a subagent starts.
    evaluate_session_start(
        {"hook_event_name": "SessionStart", "source": "startup", "session_id": "parent-1", "cwd": str(stale_wt)},
        host="codex",
        mirrors_path=mirrors_file,
    )
    record_post_compact({"hook_event_name": "PostCompact", "session_id": "parent-1", "cwd": str(stale_wt)}, host="codex")

    sub_out = evaluate_session_start(
        {
            "hook_event_name": "SubagentStart",
            "session_id": "parent-1",
            "agent_id": "child-abc",
            "cwd": str(stale_wt),
        },
        host="codex",
        mirrors_path=mirrors_file,
    )
    assert sub_out["hookSpecificOutput"]["hookEventName"] == "SubagentStart"
    assert "model-v2" in sub_out["hookSpecificOutput"]["additionalContext"]

    # SubagentStart MUST NOT have cleared parent-1's pending post-compact re-injection!
    parent_out = evaluate_task_watch(
        {"hook_event_name": "PreToolUse", "session_id": "parent-1", "cwd": str(stale_wt)},
        host="codex",
        mirrors_path=mirrors_file,
        cache_seconds=15,
    )
    assert "上下文已压缩" in parent_out["hookSpecificOutput"]["additionalContext"]


def test_dirty_mirror_stall_surfaces_in_health_doctor_and_session_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirrors_file, _, mirror, pusher, _ = _setup_stale_workspace(tmp_path, monkeypatch)

    # Make the primary mirror dirty so mirror-sync skips repeatedly
    (mirror / "dirty.tmp").write_text("uncommitted\n", encoding="utf-8")
    for _ in range(DEFAULT_DIRTY_STALL_WARN_SKIPS):
        res = sync_mirrors(project_id="proj", registry_path=mirrors_file)
        assert res["results"][0]["status"] == "skipped_dirty"

    health = inspect_mirrors_health(registry_path=mirrors_file)
    assert len(health) == 1
    assert health[0]["dirty_stall"] is True
    assert health[0]["consecutive_dirty_skips"] == DEFAULT_DIRTY_STALL_WARN_SKIPS
    assert health[0]["healthy"] is False

    doc = run_doctor(
        registry_path=mirrors_file,
        antigravity_config=tmp_path / "agy.json",
        codex_hooks_config=tmp_path / "codex.json",
        codex_toml_config=tmp_path / "codex.toml",
        claude_config=tmp_path / "claude.json",
        platform_override="darwin",
        launch_agents_dir=tmp_path / "LaunchAgents",
        check_runtime=False,
    )
    assert any("auto-ff is stalled by dirty working tree" in w for w in doc["warnings"])

    ss_out = evaluate_session_start(
        {"hook_event_name": "SessionStart", "source": "startup", "session_id": "s-dirty", "cwd": str(mirror)},
        host="codex",
        mirrors_path=mirrors_file,
    )
    assert "同步卡滞" in ss_out["hookSpecificOutput"]["additionalContext"]

    # Cleaning the mirror lets sync fast-forward and clears dirty_stall & skip streak
    (mirror / "dirty.tmp").unlink()
    clean_res = sync_mirrors(project_id="proj", registry_path=mirrors_file)
    assert clean_res["results"][0]["status"] == "updated"
    health_after = inspect_mirrors_health(registry_path=mirrors_file)
    assert health_after[0]["dirty_stall"] is False
    assert health_after[0]["consecutive_dirty_skips"] == 0
    assert health_after[0]["healthy"] is True


def test_post_compact_and_guard_watch_fast_path_zero_heavy_imports_and_fail_open(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    src_dir = str(repo_root / "src")
    for subcmd in ("post-compact", "guard-watch"):
        code = (
            f"import json, sys; sys.path.insert(0, {src_dir!r}); "
            f"from dcp.cli import main; rc = main(['hook', {subcmd!r}, '--host', 'codex']); "
            "heavy = [m for m in sys.modules if m.startswith(('dcp.server', 'dcp.core', 'dcp.pipeline'))]; "
            "print('HEAVY:' + json.dumps(heavy)); sys.exit(rc)"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            input="{bad json",
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        lines = proc.stdout.strip().splitlines()
        assert json.loads(lines[0]) == {}
        assert lines[1] == "HEAVY:[]"

    assert cli_main(["hook", "post-compact", "--help"]) == 0
    assert "post-compact" in capsys.readouterr().out
    assert cli_main(["hook", "guard-watch", "--help"]) == 0
    assert "guard-watch" in capsys.readouterr().out


def test_clean_local_commits_must_not_hide_a_stalled_mirror(tmp_path, monkeypatch):
    from dcp.cli.guard_session import record_mirror_sync_status

    mirrors_file = tmp_path / "mirrors.json"
    monkeypatch.setenv("DCP_STATE_DIR", str(tmp_path / "state"))
    _, mirror, pusher = _init_canonical_and_mirror(tmp_path, "split")
    register_local_mirror("split", mirror, registry_path=mirrors_file)
    def health():
        return inspect_mirrors_health(registry_path=mirrors_file)[0]

    assert health()["relation"] == "equal"
    (mirror / "my.txt").write_text("local")
    _git(mirror, "add", ".")
    _git(mirror, "commit", "-m", "local")
    local = _git(mirror, "rev-parse", "HEAD")
    assert health()["relation"] == "ahead" and not health()["healthy"]
    _push_commit(pusher, "theirs.txt", "remote", "remote")
    _git(mirror, "fetch", "canonical-local", "main")
    record_mirror_sync_status("split", "skipped_diverged", now=1)
    record_mirror_sync_status("split", "skipped_diverged", now=2)
    info = health()
    assert info["relation"] == "diverged" and not info["can_fast_forward"] and not info["healthy"]
    assert info["behind_count"] == info["ahead_count"] == 1
    assert info["consecutive_skips"] == 2 and info["skipped_seconds"] > 0
    assert _git(mirror, "rev-parse", "HEAD") == local
