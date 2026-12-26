"""Regression tests for CLI-350: worktree GC terminal verification, session pruning, A2A archived fast-fail, and failures --last-outcome filter."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import URLError

import pytest

from dcp.cli import guard_session, worktree_gc
from dcp.cli.client import _LocalAppClient
from dcp.cli.coord_relay import CoordRelayRunner
from dcp.cli.main import main
from dcp.cli.workspace_guard import (
    _git_text,
    create_worktree,
    gc_worktrees,
    register_local_mirror,
    sync_mirrors,
    write_local_claim_state,
)
from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.core.contracts import StepResult, VerificationResult
from dcp.core.errors import ValidationError
from dcp.core.test_failures import ingest_verification_result
from dcp.server import ControlPlaneApp
from test_guide_worktree_ux import _git, _init_bare_and_mirror

THREAD = "12345678-1234-4567-89ab-0123456789ab"


def _age_worktree(wt: Path, age_seconds: float) -> None:
    old_ts = time.time() - age_seconds
    for p in (wt, wt / ".git"):
        if p.exists():
            os.utime(p, (old_ts, old_ts))
    git_head = Path(_git(wt, "rev-parse", "--git-path", "HEAD"))
    if not git_head.is_absolute():
        git_head = (wt / git_head).resolve()
    if git_head.exists():
        os.utime(git_head, (old_ts, old_ts))


def _make_commit(wt: Path, filename: str, content: str, message: str) -> str:
    (wt / filename).write_text(content, encoding="utf-8")
    _git(wt, "add", filename)
    _git(wt, "commit", "-m", message)
    return _git(wt, "rev-parse", "HEAD")


@pytest.fixture
def gc_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DCP_MIRRORS_FILE", str(tmp_path / "local_mirrors.json"))
    monkeypatch.setenv("DCP_WORKTREES_FILE", str(tmp_path / "worktrees.toml"))
    monkeypatch.delenv("DCP_CONFIG", raising=False)
    monkeypatch.delenv("DCP_AUTO_WORKTREE_GC_INTERVAL_SECONDS", raising=False)
    bare, primary = _init_bare_and_mirror(tmp_path)
    (primary / ".dcp.toml").write_text(
        f'project = "demo"\n[worktree]\nroot_dir = "{(tmp_path / "wt-root").as_posix()}"\n',
        encoding="utf-8",
    )
    _git(primary, "add", ".dcp.toml")
    _git(primary, "commit", "-m", "configure worktree root")
    _git(primary, "push", "origin", "main")
    register_local_mirror("demo", primary)
    monkeypatch.chdir(tmp_path)
    return tmp_path, bare, primary


def test_worktree_gc_done_requires_commit_match_and_server_grace_and_guards(gc_env):
    _, _, primary = gc_env
    now = time.time()
    past = now - 3600

    # 1. Done task whose source_commit_sha matches wt_head and past server updated_at grace -> reclaimable
    wt_done_match = Path(create_worktree("T-match", project_id="demo", fetch=False)["worktree_path"])
    sha_match = _make_commit(wt_done_match, "match.txt", "ok\n", "squash feature")
    write_local_claim_state("demo", "T-match", "tok-match", cwd=wt_done_match)

    # 2. Historical squash-merged done task resolved via DCP-Source-Commit trailer on merged_sha -> reclaimable
    wt_done_trailer = Path(create_worktree("T-trailer", project_id="demo", fetch=False)["worktree_path"])
    sha_trailer_src = _make_commit(wt_done_trailer, "trailer.txt", "ok\n", "source commit")
    write_local_claim_state("demo", "T-trailer", "tok-trailer", cwd=wt_done_trailer)
    (primary / "squashed.txt").write_text("squashed\n", encoding="utf-8")
    _git(primary, "add", "squashed.txt")
    _git(primary, "commit", "-m", f"squash T-trailer\n\nDCP-Task: T-trailer\nDCP-Source-Commit: {sha_trailer_src}")
    _git(primary, "push", "origin", "main")
    merged_trailer_sha = _git(primary, "rev-parse", "HEAD")

    # 2b. Conflicting DCP-Source-Commit trailers on merged_sha -> RETAINED (ambiguous source SHA rejected)
    wt_multi_trailer = Path(create_worktree("T-multi-trailer", project_id="demo", fetch=False)["worktree_path"])
    sha_multi_src = _make_commit(wt_multi_trailer, "multi.txt", "ok\n", "multi source")
    write_local_claim_state("demo", "T-multi-trailer", "tok-mt", cwd=wt_multi_trailer)
    (primary / "multi-squashed.txt").write_text("squashed\n", encoding="utf-8")
    _git(primary, "add", "multi-squashed.txt")
    _git(
        primary,
        "commit",
        "-m",
        f"squash T-multi-trailer\n\nDCP-Source-Commit: {sha_multi_src}\nDCP-Source-Commit: {'c' * 40}",
    )
    _git(primary, "push", "origin", "main")
    merged_multi_sha = _git(primary, "rev-parse", "HEAD")

    # 3. Done task with NEW local unmerged commit after landing (wt_head != delivered source SHA) -> RETAINED
    wt_done_extra = Path(create_worktree("T-extra", project_id="demo", fetch=False)["worktree_path"])
    sha_delivered = _make_commit(wt_done_extra, "part1.txt", "v1\n", "delivered commit")
    _make_commit(wt_done_extra, "part2.txt", "v2\n", "follow-up unmerged commit")
    write_local_claim_state("demo", "T-extra", "tok-extra", cwd=wt_done_extra)
    _age_worktree(wt_done_extra, 7200)

    # 4. Done task with aged local directory mtime but recent server updated_at (within 600s grace) -> RETAINED
    wt_done_recent_srv = Path(create_worktree("T-recent", project_id="demo", fetch=False)["worktree_path"])
    sha_recent = _make_commit(wt_done_recent_srv, "recent.txt", "ok\n", "recent done")
    write_local_claim_state("demo", "T-recent", "tok-recent", cwd=wt_done_recent_srv)
    _age_worktree(wt_done_recent_srv, 7200)

    # 5. Done task missing server completion timestamp -> conservatively RETAINED under grace
    wt_done_no_ts = Path(create_worktree("T-nots", project_id="demo", fetch=False)["worktree_path"])
    sha_nots = _make_commit(wt_done_no_ts, "nots.txt", "ok\n", "no ts")
    write_local_claim_state("demo", "T-nots", "tok-nots", cwd=wt_done_no_ts)

    # 6. Done task with dirty files or git lock -> RETAINED
    wt_done_dirty = Path(create_worktree("T-dirty", project_id="demo", fetch=False)["worktree_path"])
    sha_dirty = _make_commit(wt_done_dirty, "d.txt", "v1\n", "commit")
    (wt_done_dirty / "untracked.txt").write_text("keep\n", encoding="utf-8")
    write_local_claim_state("demo", "T-dirty", "tok-dirty", cwd=wt_done_dirty)

    wt_done_locked = Path(create_worktree("T-locked", project_id="demo", fetch=False)["worktree_path"])
    sha_locked = _make_commit(wt_done_locked, "l.txt", "v1\n", "commit")
    write_local_claim_state("demo", "T-locked", "tok-locked", cwd=wt_done_locked)
    _git(primary, "worktree", "lock", str(wt_done_locked))

    # 7. Claimed task -> RETAINED; Cancelled with ahead=1 -> RETAINED; Cancelled with ahead=0 -> RECLAIMED
    wt_claimed = Path(create_worktree("T-claimed", project_id="demo", fetch=False)["worktree_path"])
    _make_commit(wt_claimed, "wip.txt", "wip\n", "wip")
    write_local_claim_state("demo", "T-claimed", "tok-claimed", cwd=wt_claimed)

    wt_cancel_ahead = Path(create_worktree("T-cancel-ahead", project_id="demo", fetch=False)["worktree_path"])
    _make_commit(wt_cancel_ahead, "cancel.txt", "wip\n", "cancelled unmerged")
    write_local_claim_state("demo", "T-cancel-ahead", "tok-ca", cwd=wt_cancel_ahead)

    wt_cancel_clean = Path(create_worktree("T-cancel-clean", project_id="demo", fetch=False)["worktree_path"])
    write_local_claim_state("demo", "T-cancel-clean", "tok-cc", cwd=wt_cancel_clean)

    calls: list[str] = []

    def fake_fetcher(project_id: str):
        calls.append(project_id)
        return {
            "T-match": {"state": "done", "updated_at": past, "context": {"completion_summary": {"source_commit_sha": sha_match}}},
            "T-trailer": {"state": "done", "updated_at": past, "context": {"completion_summary": {"commit_sha": merged_trailer_sha}}},
            "T-multi-trailer": {"state": "done", "updated_at": past, "context": {"completion_summary": {"commit_sha": merged_multi_sha}}},
            "T-extra": {"state": "done", "updated_at": past, "context": {"completion_summary": {"source_commit_sha": sha_delivered}}},
            "T-recent": {"state": "done", "updated_at": now - 30, "context": {"completion_summary": {"source_commit_sha": sha_recent}}},
            "T-nots": {"state": "done", "context": {"completion_summary": {"source_commit_sha": sha_nots}}},
            "T-dirty": {"state": "done", "updated_at": past, "context": {"completion_summary": {"source_commit_sha": sha_dirty}}},
            "T-locked": {"state": "done", "updated_at": past, "context": {"completion_summary": {"source_commit_sha": sha_locked}}},
            "T-claimed": {"state": "claimed", "updated_at": past},
            "T-cancel-ahead": {"state": "cancelled", "updated_at": past},
            "T-cancel-clean": {"state": "cancelled", "updated_at": past},
        }

    report = gc_worktrees(project_id="demo", apply=True, task_state_fetcher=fake_fetcher)["projects"][0]
    assert calls == ["demo"]
    rows = {Path(r["path"]).name: r for r in report["linked_worktrees"]}

    assert rows[wt_done_match.name]["removed"] is True and not wt_done_match.exists()
    assert rows[wt_done_match.name]["server_task_state"] == "done"

    assert rows[wt_done_trailer.name]["removed"] is True and not wt_done_trailer.exists()
    assert rows[wt_done_trailer.name]["server_task_state"] == "done"

    assert rows[wt_multi_trailer.name]["removable_candidate"] is False and wt_multi_trailer.exists()
    assert "not matching landed commit" in rows[wt_multi_trailer.name]["retain_reason"]

    assert rows[wt_done_extra.name]["removable_candidate"] is False and wt_done_extra.exists()
    assert "not matching landed commit" in rows[wt_done_extra.name]["retain_reason"]

    assert rows[wt_done_recent_srv.name]["removable_candidate"] is False and wt_done_recent_srv.exists()
    assert "grace window" in rows[wt_done_recent_srv.name]["retain_reason"]

    assert rows[wt_done_no_ts.name]["removable_candidate"] is False and wt_done_no_ts.exists()
    assert "timestamp is unavailable" in rows[wt_done_no_ts.name]["retain_reason"]

    assert rows[wt_done_dirty.name]["removable_candidate"] is False and wt_done_dirty.exists()
    assert rows[wt_done_locked.name]["removable_candidate"] is False and wt_done_locked.exists()
    assert rows[wt_claimed.name]["removable_candidate"] is False and wt_claimed.exists()

    assert rows[wt_cancel_ahead.name]["removable_candidate"] is False and wt_cancel_ahead.exists()
    assert "Cancelled DCP task (demo/T-cancel-ahead) still has 1 unmerged commit(s)." in rows[wt_cancel_ahead.name]["retain_reason"]

    assert rows[wt_cancel_clean.name]["removed"] is True and not wt_cancel_clean.exists()
    _git(primary, "worktree", "unlock", str(wt_done_locked))


def test_worktree_gc_rechecks_head_and_claim_inside_checkout_lock_before_teardown(
    gc_env, monkeypatch: pytest.MonkeyPatch
):
    tmp_path, _, _ = gc_env
    hook_marker = tmp_path / "teardown-ran"
    worktrees_toml = tmp_path / "worktrees.toml"
    worktrees_toml.write_text(
        f'[projects.demo]\nteardown = ["{sys.executable}", "-c", "open({str(hook_marker)!r}, \'w\').write(\'ran\')"]\n',
        encoding="utf-8",
    )
    worktrees_toml.chmod(0o600)

    wt_race = Path(create_worktree("T-race", project_id="demo", fetch=False)["worktree_path"])
    sha_delivered = _make_commit(wt_race, "base.txt", "v1\n", "delivered")
    write_local_claim_state("demo", "T-race", "tok-race", cwd=wt_race)

    def racing_fetcher(_pid: str):
        # Simulate a local commit landing in the worktree during the Core lookup window.
        _make_commit(wt_race, "late.txt", "new work\n", "new commit during lookup")
        return {
            "T-race": {
                "state": "done",
                "updated_at": time.time() - 3600,
                "context": {"completion_summary": {"source_commit_sha": sha_delivered}},
            }
        }

    report = gc_worktrees(project_id="demo", apply=True, task_state_fetcher=racing_fetcher)["projects"][0]
    row = report["linked_worktrees"][0]
    assert row["removed"] is False
    assert "HEAD changed" in row["remove_error"]
    assert not hook_marker.exists()
    assert wt_race.exists()

    # Also verify claim identity change inside lookup/lock window cancels teardown & removal.
    wt_claim_race = Path(create_worktree("T-crace", project_id="demo", fetch=False)["worktree_path"])
    sha_crace = _make_commit(wt_claim_race, "c.txt", "v1\n", "delivered")
    write_local_claim_state("demo", "T-crace", "tok-old", cwd=wt_claim_race)

    def claim_racing_fetcher(_pid: str):
        write_local_claim_state("demo", "T-new-task", "tok-new", cwd=wt_claim_race)
        return {
            "T-crace": {
                "state": "done",
                "updated_at": time.time() - 3600,
                "context": {"completion_summary": {"source_commit_sha": sha_crace}},
            }
        }

    report2 = gc_worktrees(project_id="demo", apply=True, task_state_fetcher=claim_racing_fetcher)["projects"][0]
    row2 = next(r for r in report2["linked_worktrees"] if Path(r["path"]).name == wt_claim_race.name)
    assert row2["removed"] is False
    assert "claim changed" in row2["remove_error"]
    assert not hook_marker.exists()
    assert wt_claim_race.exists()

    # Also verify a commit created DURING teardown blocks `git worktree remove` via the post-teardown recheck.
    wt_teardown_race = Path(create_worktree("T-tdrace", project_id="demo", fetch=False)["worktree_path"])
    sha_td = _make_commit(wt_teardown_race, "td.txt", "v1\n", "delivered")
    write_local_claim_state("demo", "T-tdrace", "tok-td", cwd=wt_teardown_race)
    td_script = tmp_path / "mutate_head.py"
    td_script.write_text(
        "import os, pathlib, subprocess\n"
        "wt = pathlib.Path(os.environ['DCP_WORKTREE_PATH'])\n"
        "(wt / 'created_in_teardown.txt').write_text('keep\\n', encoding='utf-8')\n"
        "subprocess.run(['git', '-C', str(wt), 'add', 'created_in_teardown.txt'], check=True)\n"
        "subprocess.run(['git', '-C', str(wt), 'commit', '-m', 'late commit in teardown'], check=True)\n",
        encoding="utf-8",
    )
    worktrees_toml.write_text(
        f'[projects.demo]\nteardown = ["{sys.executable}", "{td_script.as_posix()}"]\n',
        encoding="utf-8",
    )
    report3 = gc_worktrees(
        project_id="demo",
        apply=True,
        task_state_fetcher=lambda _pid: {
            "T-tdrace": {
                "state": "done",
                "updated_at": time.time() - 3600,
                "context": {"completion_summary": {"source_commit_sha": sha_td}},
            }
        },
    )["projects"][0]
    row3 = next(r for r in report3["linked_worktrees"] if Path(r["path"]).name == wt_teardown_race.name)
    assert row3["hooks"]["teardown"]["status"] == "succeeded"
    assert row3["removed"] is False
    assert "HEAD changed" in row3["remove_error"]
    assert wt_teardown_race.exists()
    assert (wt_teardown_race / "created_in_teardown.txt").is_file()


def test_worktree_gc_cli_remote_args_offline_degradation_and_status_timeout(
    gc_env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    tmp_path, _, _ = gc_env

    wt_done = Path(create_worktree("T-remote", project_id="demo", fetch=False)["worktree_path"])
    sha_done = _make_commit(wt_done, "r.txt", "ok\n", "squash commit")
    write_local_claim_state("demo", "T-remote", "tok-r", cwd=wt_done)

    # 1. Offline/unreachable Core degrades gracefully; `--core-url` and `--config` are accepted (exit 0, not 2).
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *_a, **_kw: (_ for _ in ()).throw(URLError("connection refused")),
    )
    assert main(["--core-url", "http://127.0.0.1:9", "worktree", "gc", "--project", "demo", "--dry-run"]) == 0
    offline_out = json.loads(capsys.readouterr().out)
    assert offline_out["projects"][0]["linked_worktrees"][0]["removable_candidate"] is False

    cfg = tmp_path / "client.toml"
    cfg.write_text('core_url = "http://core.example"\ntoken_env = "TEST_GC_TOK"\n', encoding="utf-8")
    monkeypatch.setenv("TEST_GC_TOK", "tok-abc")
    seen_req: list[tuple[str, str | None]] = []

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return json.dumps(
                {
                    "tasks": [
                        {
                            "task_id": "T-remote",
                            "state": "done",
                            "updated_at": time.time() - 3600,
                            "context": {"completion_summary": {"source_commit_sha": sha_done}},
                        }
                    ]
                }
            ).encode("utf-8")

    def fake_urlopen(req, timeout=5):
        seen_req.append((req.full_url, req.get_header("Authorization")))
        return _FakeResp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    assert main(["--config", str(cfg), "worktree", "gc", "--project", "demo", "--dry-run"]) == 0
    cfg_out = json.loads(capsys.readouterr().out)
    assert seen_req == [("http://core.example/v1/projects/demo/tasks", "Bearer tok-abc")]
    assert cfg_out["projects"][0]["linked_worktrees"][0]["removable_candidate"] is True
    assert cfg_out["projects"][0]["linked_worktrees"][0]["server_task_state"] == "done"

    # 2. Single worktree `git status --porcelain` timeout retains only that worktree and continues scanning others.
    wt_other = Path(create_worktree("T-other", project_id="demo", fetch=False)["worktree_path"])
    real_git = _git_text
    wt_done_resolved = wt_done.resolve()

    def flaky_git(repo: Path, *args: str, timeout: float = 15):
        if Path(repo).resolve() == wt_done_resolved and "status" in args:
            raise subprocess.TimeoutExpired(cmd=["git", "status"], timeout=timeout)
        return real_git(repo, *args, timeout=timeout)

    monkeypatch.setattr("dcp.cli.workspace_guard._git_text", flaky_git)
    res_to = gc_worktrees(
        project_id="demo",
        apply=True,
        task_state_fetcher=lambda _pid: {
            "T-remote": {"state": "done", "updated_at": time.time() - 3600, "source_commit_sha": sha_done}
        },
    )["projects"][0]
    rows_to = {Path(r["path"]).name: r for r in res_to["linked_worktrees"]}
    assert rows_to[wt_done.name]["removable_candidate"] is False and "Timed out" in rows_to[wt_done.name]["retain_reason"]
    assert rows_to[wt_other.name]["removed"] is True and not wt_other.exists()
    monkeypatch.setattr("dcp.cli.workspace_guard._git_text", real_git)

    # 3. `--db` read-only task-state lookup reclaims done worktree with matching source_commit_sha.
    db_path = tmp_path / "core.db"
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(ProjectSpec.from_dict({"project_id": "demo"}))
    app.tasks.add_task("demo", TaskSpec(task_id="T-remote", title="done task"))
    app.tasks.complete_task("demo", "T-remote", summary={"source_commit_sha": sha_done}, now=time.time() - 3600)

    assert main(["--db", str(db_path), "worktree", "gc", "--project", "demo", "--apply"]) == 0
    db_out = json.loads(capsys.readouterr().out)
    assert db_out["projects"][0]["removed_count"] == 1
    assert not wt_done.exists()


def test_unified_session_pruning_preserves_lock_anchors_and_respects_flock(
    gc_env, monkeypatch: pytest.MonkeyPatch
):
    tmp_path, _, _ = gc_env
    sessions_dir = tmp_path / "state" / "workspace-guard" / "sessions"
    sessions_dir.mkdir(parents=True)
    now = time.time()
    old_ts = now - 10 * 86400
    fresh_ts = now - 60

    exp_json = sessions_dir / "expired.json"
    exp_lock = sessions_dir / "expired.lock"
    exp_json.write_text('{"k":"expired"}\n', encoding="utf-8")
    exp_lock.write_text("", encoding="utf-8")
    os.utime(exp_json, (old_ts, old_ts))
    os.utime(exp_lock, (old_ts, old_ts))

    held_json = sessions_dir / "held.json"
    held_lock = sessions_dir / "held.lock"
    held_json.write_text('{"k":"held"}\n', encoding="utf-8")
    held_lock.write_text("", encoding="utf-8")
    os.utime(held_json, (old_ts, old_ts))
    os.utime(held_lock, (old_ts, old_ts))

    active_json = sessions_dir / "active.json"
    active_lock = sessions_dir / "active.lock"
    active_json.write_text('{"k":"active"}\n', encoding="utf-8")
    active_lock.write_text("", encoding="utf-8")
    os.utime(active_json, (fresh_ts, fresh_ts))
    os.utime(active_lock, (old_ts, old_ts))

    # Symlink .lock MUST be skipped safely (never unlinking the target or falling back to unlocked deletion).
    sym_target = tmp_path / "external-target"
    sym_target.write_text("untouched", encoding="utf-8")
    sym_json = sessions_dir / "symlinked.json"
    sym_lock = sessions_dir / "symlinked.lock"
    sym_json.write_text('{"k":"sym"}\n', encoding="utf-8")
    os.utime(sym_json, (old_ts, old_ts))
    sym_lock.symlink_to(sym_target)

    # Expired .json initially without a .lock still uses the same O_CREAT|O_NOFOLLOW flock protocol.
    nolock_json = sessions_dir / "nolock.json"
    nolock_json.write_text('{"k":"nolock"}\n', encoding="utf-8")
    os.utime(nolock_json, (old_ts, old_ts))

    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, sys, time; fh = open(sys.argv[1], 'r+b'); "
            "fcntl.flock(fh.fileno(), fcntl.LOCK_EX); print('READY', flush=True); time.sleep(30)",
            str(held_lock),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "READY"

        monkeypatch.setenv("DCP_AUTO_WORKTREE_GC_INTERVAL_SECONDS", "3600")
        auto = sync_mirrors(sync_all=True)["auto_worktree_gc"]
        assert auto["status"] == "completed"
        assert auto["removed_session_files"] == 2

        # Expired unlocked .json removed; .lock anchors preserved; held, fresh, and symlink-locked .json preserved.
        assert not exp_json.exists() and exp_lock.exists()
        assert not nolock_json.exists() and (sessions_dir / "nolock.lock").exists()
        assert held_json.exists() and held_lock.exists()
        assert active_json.exists() and active_lock.exists()
        assert sym_json.exists() and sym_lock.is_symlink() and sym_target.read_text(encoding="utf-8") == "untouched"

        # guard_session._prune_old_session_files uses the exact same lock-preserving helper.
        guard_session._prune_old_session_files(sessions_dir, now)
        assert exp_lock.exists() and held_json.exists() and active_json.exists() and sym_json.exists()
    finally:
        holder.terminate()
        holder.wait(timeout=5)


@pytest.mark.parametrize(
    "err_line",
    [
        "Error: thread 12345678 is archived; unarchive it first",
        "UNARCHIVE IT FIRST before sending messages",
        "Cannot queue to Archived Session",
        "cannot resume archived thread",
    ],
)
def test_a2a_codex_archived_session_fails_terminally_on_first_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, err_line: str
):
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in ("CODEX_HOME", "DCP_PROJECT", "CODEX_THREAD_ID"):
        monkeypatch.delenv(key, raising=False)

    home = tmp_path / ".codex"
    folder = home / "sessions" / datetime.now().strftime("%Y/%m/%d")
    folder.mkdir(parents=True)
    (folder / f"rollout-{THREAD}.jsonl").write_text(
        json.dumps({"timestamp": time.time(), "type": "event_msg", "payload": {"type": "task_complete"}}) + "\n",
        encoding="utf-8",
    )

    binary = tmp_path / "codex"
    binary.write_text(
        f'#!/bin/sh\necho "$1" >> "$HOME/calls"\necho {json.dumps(err_line)} >&2\nexit 1\n',
        encoding="utf-8",
    )
    binary.chmod(0o700)
    monkeypatch.setenv("DCP_CODEX_BIN", str(binary))

    app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    app.projects.register(ProjectSpec.from_dict({"project_id": "demo"}))
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="archived target"))
    app.tasks.claim_task("demo", "T-1", owner_thread=THREAD, harness="codex")
    msg = app.coordination.send_message("demo", target_task_id="T-1", body="please check", message_id="m-arch")

    runner = CoordRelayRunner(_LocalAppClient(app), observe_wait_seconds=0)
    first = runner.run_once()
    assert first["claimed"] == 1
    assert first["results"][0]["outcome"] == "failed"

    saved = app.coordination.read_message("demo", msg["message_id"])
    assert saved["delivery_state"] == "failed"
    assert saved["delivery_attempts"] == 1
    assert saved["delivery_lease_until"] is None
    assert "rebind" in saved["last_delivery_error"].lower() or "re-claim" in saved["last_delivery_error"].lower()
    assert app.coordination.claim_deliveries(now=time.time() + 3600) == []
    assert (tmp_path / "calls").read_text(encoding="utf-8").splitlines() == ["queue"]


def test_core_settle_delivery_consumes_retryable_without_misclassifying_other_harnesses(tmp_path: Path):
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    app.projects.register(ProjectSpec.from_dict({"project_id": "demo"}))
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="task"))
    app.tasks.claim_task("demo", "T-1", owner_thread="other-session", harness="claude")

    store = app.coordination
    store.send_message("demo", target_task_id="T-1", body="a", message_id="m-nonretry", now=100)
    store.send_message("demo", target_task_id="T-1", body="b", message_id="m-other", now=100)

    c1, c2 = store.claim_deliveries(now=100)
    # Explicit retryable=False terminates immediately after 1 attempt.
    r_stop = store.settle_delivery(
        "demo", "m-nonretry", claim_token=c1["delivery_claim_token"],
        outcome="failed", detail="permanent failure", retryable=False, now=101,
    )
    assert r_stop["delivery_state"] == "failed" and r_stop["delivery_lease_until"] is None

    # Non-Codex error text containing "is archived" with default retryable=True MUST remain retryable.
    r_other = store.settle_delivery(
        "demo", "m-other", claim_token=c2["delivery_claim_token"],
        outcome="failed", detail="upstream artifact is archived temporarily", now=101,
    )
    assert r_other["delivery_state"] == "failed" and r_other["delivery_lease_until"] is not None
    assert "rebind" not in r_other["last_delivery_error"].lower()

    reclaimed = store.claim_deliveries(now=120)
    assert [row["message_id"] for row in reclaimed] == ["m-other"]

    bad_resp = app.dispatch(
        "POST",
        "/v1/coordination/deliveries/settle",
        raw_body=json.dumps(
            {
                "project_id": "demo",
                "message_id": "m-other",
                "claim_token": reclaimed[0]["delivery_claim_token"],
                "outcome": "failed",
                "detail": "bad flag",
                "retryable": "no",
            }
        ).encode("utf-8"),
    )
    assert bad_resp.status == 400


def test_failures_list_last_outcome_filter_all_four_outcomes_http_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    db_path = tmp_path / "state.db"
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(ProjectSpec.from_dict({"project_id": "demo"}))

    argv = ("pytest", "-q", "tests/")
    sha1, sha2 = "a" * 40, "b" * 40
    with app.db.write() as conn:
        # Run 1: three failing tests -> all start with last_outcome='failed'
        ingest_verification_result(
            conn,
            VerificationResult(
                run_id="run-1", project_id="demo", aggregate_key="task:T-1", commit_sha=sha1,
                executor="local_sandbox", status="failed", duration_seconds=1.0,
                steps=(StepResult("unit", argv, 1, 1.0),),
            ),
            step_payloads={
                "unit": {
                    "capture_status": "complete",
                    "failures": [
                        {"nodeid": "tests/t.py::test_failed", "phase": "call", "exc_type": "AssertionError", "message": "boom"},
                        {"nodeid": "tests/t.py::test_passed", "phase": "call", "exc_type": "AssertionError", "message": "flaky"},
                        {"nodeid": "tests/t.py::test_interrupted", "phase": "call", "exc_type": "AssertionError", "message": "slow"},
                    ],
                }
            },
            now=100.0,
        )
        # Run 2: test_passed passes, test_interrupted is interrupted -> produces passed + interrupted outcomes
        ingest_verification_result(
            conn,
            VerificationResult(
                run_id="run-2", project_id="demo", aggregate_key="task:T-2", commit_sha=sha2,
                executor="local_sandbox", status="failed", duration_seconds=1.0,
                steps=(StepResult("unit", argv, -9, 1.0, timed_out=True),),
            ),
            step_payloads={
                "unit": {
                    "capture_status": "partial",
                    "failures": [
                        {"nodeid": "tests/t.py::test_failed", "phase": "call", "exc_type": "AssertionError", "message": "boom"},
                    ],
                    "passed_nodeids": ["tests/t.py::test_passed"],
                    "interrupted_tests": [{"nodeid": "tests/t.py::test_interrupted", "started_ts": 200.0}],
                }
            },
            now=200.0,
        )
        # Run 3: failed pytest run without structured events -> last_outcome='unknown'
        ingest_verification_result(
            conn,
            VerificationResult(
                run_id="run-3", project_id="demo", aggregate_key="task:T-3", commit_sha=sha2,
                executor="local_sandbox", status="failed", duration_seconds=1.0,
                steps=(StepResult("unit", argv, -9, 1.0, timed_out=True),),
            ),
            now=300.0,
        )

    expected = {
        "failed": ["tests/t.py::test_failed"],
        "passed": ["tests/t.py::test_passed"],
        "interrupted": ["tests/t.py::test_interrupted"],
        "unknown": ["<unknown:unit>"],
    }
    for outcome, nodeids in expected.items():
        resp = app.dispatch("GET", "/v1/projects/demo/test-failures", query={"last_outcome": outcome})
        assert resp.status == 200
        assert [c["nodeid"] for c in resp.body["cases"]] == nodeids

    bad = app.dispatch("GET", "/v1/projects/demo/test-failures", query={"last_outcome": "bogus"})
    assert bad.status == 400 and bad.body["error"] == "validation_error"
    with pytest.raises(ValidationError):
        app.test_failures.list_cases("demo", last_outcome="bogus")

    # CLI end-to-end filtering for failed + interrupted + invalid exit 2
    assert main(["--db", str(db_path), "failures", "list", "--project", "demo", "--status", "open", "--last-outcome", "failed"]) == 0
    assert [c["nodeid"] for c in json.loads(capsys.readouterr().out)["cases"]] == ["tests/t.py::test_failed"]

    assert main(["--db", str(db_path), "failures", "list", "--project", "demo", "--last-outcome", "interrupted"]) == 0
    assert [c["nodeid"] for c in json.loads(capsys.readouterr().out)["cases"]] == ["tests/t.py::test_interrupted"]

    with pytest.raises(SystemExit) as exc:
        main(["--db", str(db_path), "failures", "list", "--project", "demo", "--last-outcome", "invalid"])
    assert exc.value.code == 2
