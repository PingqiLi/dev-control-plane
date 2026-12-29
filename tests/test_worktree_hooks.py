"""Exercise machine-local commands, real Git lifecycle and interprocess slot locking."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from dcp.cli import worktree_hooks as hooks
from dcp.cli.main import main
from dcp.cli.workspace_guard import create_worktree, gc_worktrees, register_local_mirror
from dcp.core import TaskSpec
from test_docs_as_caller import make_app
from test_guide_worktree_ux import _git, _init_bare_and_mirror


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DCP_MIRRORS_FILE", str(tmp_path / "local_mirrors.json"))
    monkeypatch.delenv("DCP_CONFIG", raising=False)
    config = tmp_path / "worktrees.toml"
    monkeypatch.setenv("DCP_WORKTREES_FILE", str(config))
    return config


@pytest.fixture
def mirror(local, tmp_path, monkeypatch):
    _, primary = _init_bare_and_mirror(tmp_path)
    register_local_mirror("demo", primary)
    monkeypatch.chdir(tmp_path)
    return primary


def command(source, *args):
    return json.dumps([sys.executable, "-I", "-c", source, *map(str, args)])


def create(name="T-1", **options):
    return create_worktree(name, project_id="demo", root_dir=Path.cwd(), fetch=False, **options)


def gc(**options):
    return gc_worktrees(project_id="demo", **options)["projects"][0]["linked_worktrees"]


def test_never_load_commands_from_git_or_another_project(mirror, local, tmp_path, monkeypatch):
    marker = tmp_path / "untrusted"
    untrusted = command("import pathlib, sys; pathlib.Path(sys.argv[1]).touch()", marker)
    (mirror / ".dcp.toml").write_text(f'[worktree]\nsetup = {untrusted}\nteardown = {untrusted}\n')
    local.write_text(f"[projects.other]\nsetup = {untrusted}\nteardown = {untrusted}\n")
    assert create()["hooks"]["setup"]["reason"] == "not_configured"
    assert gc(apply=True)[0]["hooks"]["teardown"]["reason"] == "not_configured"
    inside = mirror / "worktrees.toml"
    inside.write_text(f"[projects.demo]\nsetup = {untrusted}\n")
    local.unlink()
    local.symlink_to(inside)
    with pytest.raises(ValueError, match="outside Git"):
        create("T-2")
    monkeypatch.setenv("DCP_WORKTREES_FILE", "worktrees.toml")
    with pytest.raises(ValueError, match="absolute"):
        create("T-3")
    assert not marker.exists()


@pytest.mark.parametrize("value", ['"echo unsafe"', '[]', '[""]', '["  "]', '["echo", 1]', '["./setup"]'])
@pytest.mark.parametrize("stage", ["setup", "teardown"])
def test_reject_invalid_argv(local, stage, value):
    local.write_text(f"[projects.demo]\n{stage} = {value}")
    with pytest.raises(ValueError, match=stage):
        hooks.configure("demo")


@pytest.mark.parametrize("setting", [
    "timeout_seconds = nan", "timeout_seconds = 0", "port_stride = -1",
    "port_slots = true", "port_base = 65536", "port_slots = 10000",
])
def test_invalid_limits(local, setting):
    local.write_text(f"[projects.demo]\n{setting}")
    with pytest.raises(ValueError, match=setting.split()[0]):
        hooks.configure("demo")


def test_default_local_file_permissions(local, monkeypatch):
    monkeypatch.delenv("DCP_WORKTREES_FILE")
    config = Path.home() / ".config/dcp/worktrees.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[projects.demo]\nsetup = ["true"]')
    assert hooks.configure("demo").setup == ["true"]
    config.chmod(0o666)
    with pytest.raises(ValueError, match="operator-owned"):
        hooks.configure("demo")


def test_real_setup_after_hydration_and_teardown_before_removal(mirror, local, tmp_path):
    (mirror / ".dcp.toml").write_text('[worktree]\ncopy_paths = [".env.local"]')
    (mirror / ".env.local").write_text("hydrated")
    log = tmp_path / "events"
    script = """
import json, os, sys
from pathlib import Path
assert Path.cwd() == Path(os.environ["DCP_WORKTREE_PATH"])
assert Path(".git").is_file()
if sys.argv[2] == "setup":
    assert Path(".env.local").read_text() == "hydrated"
    Path(".env.local").unlink()
assert sys.argv[3] == "$(exit 1) *"
env = {key: os.environ[key] for key in sys.argv[4:]}
with open(sys.argv[1], "a") as f:
    print(json.dumps([sys.argv[2], env]), file=f)
"""
    expected = {
        "DCP_WORKTREE_PATH": str(tmp_path / "demo-t-1"), "DCP_WORKTREE_NAME": "demo-t-1",
        "DCP_BRANCH": "topic", "DCP_TASK_ID": "T-1", "DCP_PORT_SLOT": "0", "DCP_PORT_BASE": "20000",
    }
    setup = command(script, log, "setup", "$(exit 1) *", *expected)
    teardown = command(script, log, "teardown", "$(exit 1) *", *expected)
    local.write_text(f"[projects.demo]\nport_base = 20000\nport_stride = 12\nsetup = {setup}\nteardown = {teardown}")
    receipt = create(branch="topic")
    assert receipt["port_slot"] == 0 and receipt["env"] == expected
    assert receipt["hooks"]["setup"]["status"] == "succeeded"
    dry, = gc()
    assert dry["env"] == expected and dry["hooks"]["teardown"]["status"] == "skipped"
    assert json.loads(log.read_text()) == ["setup", expected]
    local.write_text(f"[projects.demo]\nport_base = 30000\nteardown = {teardown}")
    row, = gc(apply=True)
    assert row["removed"] and not Path(row["path"]).exists()
    assert row["hooks"]["teardown"]["status"] == "succeeded"
    assert row["env"] == expected and row["port_slot"] == 0
    assert [json.loads(line) for line in log.read_text().splitlines()] == [["setup", expected], ["teardown", expected]]
    assert hooks.snapshot(prune=False) == {}
    assert create("T-2")["port_slot"] == 0


def test_no_hooks_cli_still_reserves_and_releases(mirror, local, tmp_path, capsys):
    fail = command("raise SystemExit(14)")
    local.write_text(f"[projects.demo]\nsetup = {fail}\nteardown = {fail}\nport_base = 18000")
    assert main(["worktree", "create", "test", "--project", "demo", "--root", str(tmp_path),
                 "--no-fetch", "--no-hooks"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["hooks"]["setup"]["reason"] == "disabled"
    assert result["port_slot"] == 0 and result["env"]["DCP_PORT_BASE"] == "18000"
    assert main(["worktree", "gc", "--apply", "--no-hooks"]) == 0
    row, = json.loads(capsys.readouterr().out)["projects"][0]["linked_worktrees"]
    assert row["removed"] and row["hooks"]["teardown"]["reason"] == "disabled"
    assert hooks.snapshot(prune=False) == {}


def test_setup_timeout_is_structured_and_tree_remains(mirror, local, tmp_path, capsys):
    slow = command("import time; time.sleep(30)")
    local.write_text(f"[projects.demo]\nsetup = {slow}\ntimeout_seconds = 0.1")
    assert main(["worktree", "create", "slow", "--project", "demo", "--root", str(tmp_path), "--no-fetch"]) == 1
    error = json.loads(capsys.readouterr().err)
    assert error["code"] == "worktree_setup_failed" and "timed out" in error["message"]
    result = error["hooks"]["setup"]
    assert result["timed_out"] and result["status"] == "failed" and result["exit_code"] != 0
    assert Path(error["worktree_path"]).exists() and error["port_slot"] == 0
    assert gc(apply=True)[0]["removed"]


@pytest.mark.parametrize("disabled", [False, True])
def test_claim_options_and_active_lease_on_setup_failure(mirror, local, tmp_path, capsys, disabled):
    app = make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec("T-1", "Make a change"))
    fail = command("import sys; print('a' * 9000 + 'end', file=sys.stderr); sys.exit(23)")
    local.write_text(f"[projects.demo]\nsetup = {fail}")
    claim = ["--db", str(app.db.path), "task", "claim", "--project", "demo", "--id", "T-1",
             "--harness", "human", "--owner", "worker"]
    for options in ([], ["--worktree", str(mirror)]):
        assert main([*claim, *options, "--no-hooks"]) == 2
        assert json.loads(capsys.readouterr().err)["code"] == "usage_error"
    rc = main([*claim, "--worktree", "--worktree-dir", str(tmp_path), "--no-fetch",
               *(["--no-hooks"] if disabled else [])])
    output = capsys.readouterr()
    receipt = json.loads(output.out if disabled else output.err)
    assert receipt["port_slot"] == 0 and receipt["env"]["DCP_TASK_ID"] == "T-1"
    setup = receipt["hooks"]["setup"]
    if disabled:
        assert rc == 0 and receipt["claim_bound"] and setup["reason"] == "disabled"
    else:
        assert rc == 1 and receipt["code"] == "worktree_setup_failed" and receipt["claim_active"]
        token = app.tasks.get("demo", "T-1").claim_token
        assert token and token not in output.err and "claim_token" not in output.err
        assert "task show" in receipt["next_action"] and Path(receipt["worktree_path"]).is_dir()
        assert "--bind" in receipt["recovery"]["bind_in_verified_checkout"]
        assert setup["stage"] == "setup" and setup["exit_code"] == 23
        assert setup["stderr"].endswith("end") and len(setup["stderr"]) <= 4096


def test_teardown_failure_retains_slot_force_respects_git_safety(mirror, local, capsys):
    fail = command("import sys; print('still running', file=sys.stderr); sys.exit(7)")
    local.write_text(f"[projects.demo]\nteardown = {fail}")
    path = Path(create()["worktree_path"])
    row, = gc(apply=True)
    assert not row["removed"] and path.exists() and "still running" in row["remove_error"]
    assert row["hooks"]["teardown"]["exit_code"] == 7
    other = create("dirty")
    assert other["port_slot"] == 1
    (Path(other["worktree_path"]) / "untracked").touch()
    assert main(["worktree", "gc", "--apply", "--force"]) == 0
    rows = json.loads(capsys.readouterr().out)["projects"][0]["linked_worktrees"]
    removed = next(item for item in rows if item["removed"])
    assert removed["hooks"]["teardown"]["forced"] and not path.exists()
    kept = next(item for item in rows if not item["removed"])
    assert kept["dirty_files"] == 1 and kept["hooks"]["teardown"]["status"] == "skipped"
    assert create("next")["port_slot"] == 0


def test_git_remove_failure_keeps_slot(mirror, local):
    dirty = command("from pathlib import Path; Path('untracked').touch()")
    local.write_text(f"[projects.demo]\nteardown = {dirty}")
    tree = create()
    row, = gc(apply=True, force=True)
    assert row["remove_error"] and not row["removed"]
    assert tree["worktree_path"] in hooks.snapshot(prune=False)
    assert create("second")["port_slot"] == 1


def test_orphan_cleanup_exhaustion_and_failed_add(mirror, local):
    local.write_text("[projects.demo]\nport_slots = 2\nport_stride = 20")
    with pytest.raises(RuntimeError, match="git worktree add failed"):
        create(branch="main")
    assert not hooks.snapshot(prune=False)
    first = create()
    second = create("T-2")
    assert second["port_slot"] == 1 and second["env"]["DCP_PORT_BASE"] == "10020"
    with pytest.raises(RuntimeError, match="no free"):
        create("T-3")
    assert not _git(mirror, "branch", "--list", "dcp/t-3")
    shutil.rmtree(first["worktree_path"])
    gc()
    assert first["worktree_path"] in hooks.snapshot(prune=False)
    assert create("T-3")["port_slot"] == 0
    assert first["worktree_path"] not in hooks.snapshot(prune=False)


def test_parallel_processes_share_slots_and_reuse_same_path(local, tmp_path):
    paths = [tmp_path / str(i) for i in range(10)]
    for path in paths:
        path.mkdir()
    script = """
import sys, time
from pathlib import Path
from dcp.cli.worktree_hooks import reserve, Settings
with reserve(Path(sys.argv[1]), "task", Settings()) as row:
    time.sleep(0.015)
    print(row["slot"])
"""

    def allocate(path):
        env = {**os.environ, "PYTHONPATH": str(Path(hooks.__file__).resolve().parents[2])}
        return int(subprocess.check_output([sys.executable, "-c", script, str(path)], env=env, timeout=15))

    with ThreadPoolExecutor(max_workers=8) as pool:
        slots = list(pool.map(allocate, paths))
        assert sorted(slots) == list(range(len(paths)))
        assert list(pool.map(allocate, [paths[0]] * 3)) == [slots[0]] * 3
    assert len(hooks.snapshot(prune=False)) == len(paths)


def test_gc_cannot_interrupt_setup_even_with_force(mirror, monkeypatch):
    setup = hooks.setup

    def during_setup(receipt, record, settings, enabled):
        row, = gc(apply=True, force=True)
        assert not row["removed"] and row["port_slot"] == record["slot"]
        assert "in progress" in row["remove_error"]
        assert row["hooks"]["teardown"]["status"] == "skipped"
        return setup(receipt, record, settings, enabled)

    monkeypatch.setattr(hooks, "setup", during_setup)
    assert Path(create()["worktree_path"]).exists()
    assert gc(apply=True)[0]["removed"]


@pytest.mark.parametrize("location", ["mirror", "demo-t-1"])
def test_checkout_executable_cannot_shadow_local_tool(mirror, local, tmp_path, monkeypatch, location):
    (mirror / ".dcp.toml").write_text('[worktree]\ncopy_paths = ["local-tool"]')
    program = mirror / "local-tool"
    program.write_text("#!/bin/sh\ntouch unexpected\n")
    program.chmod(0o755)
    local.write_text('[projects.demo]\nsetup = ["local-tool"]')
    monkeypatch.setenv("PATH", f".{os.pathsep}{tmp_path / location}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(hooks.SetupFailed) as caught:
        create()
    tree = Path(caught.value.receipt["worktree_path"])
    assert (tree / "local-tool").is_file() and not (tree / "unexpected").exists()
    assert "linked checkout" in caught.value.receipt["hooks"]["setup"]["stderr"]


def test_gc_legacy_checkout_allocates_for_teardown_only(mirror, local, tmp_path):
    path = tmp_path / "legacy"
    _git(mirror, "worktree", "add", "--detach", str(path), "HEAD")
    check = command("import os; assert os.environ['DCP_PORT_SLOT'] == '0' and not os.environ['DCP_TASK_ID']")
    local.write_text(f"[projects.demo]\nteardown = {check}")
    assert gc()[0]["port_slot"] is None and not hooks.snapshot(prune=False)
    row, = gc(apply=True)
    assert row["port_slot"] == 0 and row["removed"] and row["env"]["DCP_BRANCH"] == "detached"
    assert row["hooks"]["teardown"]["status"] == "succeeded"
    assert hooks.snapshot(prune=False) == {}
