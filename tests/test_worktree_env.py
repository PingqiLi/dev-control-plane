"""Worktree setup through real Git checkouts, the CLI and the local TaskBoard."""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from dcp.cli import worktree_env as env
from dcp.cli.main import main
from dcp.cli.workspace_guard import (
    _git_bytes, create_worktree, load_mirrors_registry, read_local_claim_state,
    register_local_mirror, save_mirrors_registry,
)
from dcp.core import TaskSpec
from test_docs_as_caller import make_app
from test_guide_worktree_ux import _git, _init_bare_and_mirror


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DCP_CONFIG", raising=False)
    monkeypatch.delenv("DCP_MIRRORS_FILE", raising=False)
    _, primary = _init_bare_and_mirror(tmp_path)
    registry = tmp_path / "local_mirrors.json"
    register_local_mirror("demo", primary, registry_path=registry)
    monkeypatch.chdir(tmp_path)
    return primary, registry


def create(checkout, settings, name="test", **kwargs):
    primary, registry = checkout
    (primary / ".dcp.toml").write_text('project = "demo"\n[worktree]\n' + settings)
    result = create_worktree(name, project_id="demo", registry_path=registry, fetch=False, **kwargs)
    return Path(result["worktree_path"]), result["hydration"]


def test_root_priority_and_registry_roundtrip(checkout, tmp_path, monkeypatch):
    primary, registry = checkout
    monkeypatch.setattr(env.tempfile, "gettempdir", lambda: str(tmp_path))
    assert create(checkout, "", "default")[0].parent == tmp_path / "dcp-worktrees"
    settings = 'root_dir = ".trees"\ncopy_paths = [".env.local"]'
    (primary / ".env.local").write_text("value")
    assert create(checkout, settings, "project")[0].parent == primary / ".trees"
    local = tmp_path / "local"
    projects = load_mirrors_registry(registry)
    projects["demo"]["worktree"] = {"root_dir": str(local)}
    save_mirrors_registry(projects, registry)
    register_local_mirror("demo", primary, registry_path=registry)
    tree, result = create(checkout, settings, "machine")
    assert tree.parent == local
    assert result["copied"] == [".env.local"]
    assert create(checkout, settings, "cli", root_dir=Path("explicit"))[0].parent == tmp_path / "explicit"


def test_independent_files_and_directories_from_primary(checkout, tmp_path, monkeypatch):
    primary, _ = checkout
    linked = tmp_path / "linked"
    _git(primary, "worktree", "add", "--detach", str(linked), "HEAD")
    monkeypatch.chdir(linked)
    (linked / ".env.local").write_text("wrong checkout")
    (primary / ".env.local").write_text("primary")
    (primary / "fixtures").mkdir()
    (primary / "fixtures/data").write_text("old")
    (primary / "fixtures/alias").symlink_to("data")
    tree, result = create(checkout, 'copy_paths = [".env.local", "fixtures", "missing"]', root_dir=tmp_path)
    assert result["copied"] == [".env.local", "fixtures"]
    assert result["skipped"] == [{"path": "missing", "reason": "source does not exist"}]
    assert (tree / ".env.local").read_text() == "primary"
    (tree / ".env.local").write_text("new")
    (tree / "fixtures/alias").write_text("changed")
    assert (tree / "fixtures/data").read_text() == "changed"
    assert (primary / ".env.local").read_text() == "primary"
    assert (primary / "fixtures/data").read_text() == "old"


@pytest.mark.parametrize("platform,flags", [("darwin", ["-cR"]), ("linux", ["-a", "--reflink=always"])])
def test_strict_clone_commands(tmp_path, monkeypatch, platform, flags):
    source = tmp_path / "source"
    source.write_text("data")
    dest = tmp_path / "target"

    def run(command, **kwargs):
        assert command[:-1] == ["cp", *flags, "--", str(source)]
        shutil.copyfile(source, command[-1])
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(env.sys, "platform", platform)
    monkeypatch.setattr(env, "_check_clone_volume", lambda *args: None)
    monkeypatch.setattr(env.subprocess, "run", run)
    assert env._install(source, dest, "cow_clone_paths", "skip") == "cow_cloned"
    assert dest.read_text() == "data" and not dest.is_symlink()


def test_real_clone_when_available(checkout, tmp_path):
    primary, _ = checkout
    deps = primary / "deps"
    deps.mkdir()
    (deps / "package").write_text("version 1")
    (primary / "blob").write_bytes(b"data")
    tree, result = create(checkout, 'cow_clone_paths = ["deps", "blob"]', root_dir=tmp_path)
    if not result["cow_cloned"]:
        assert all("CoW clone unavailable" in item["reason"] for item in result["skipped"])
        assert not (tree / "deps").exists() and not (tree / "blob").exists()
        pytest.skip("filesystem lacks CoW support")
    assert result["cow_cloned"] == ["deps", "blob"] and not result["copied"]
    assert not (tree / "deps").is_symlink()
    (tree / "deps/package").write_text("version 2")
    (tree / "blob").write_bytes(b"changed")
    assert (deps / "package").read_text() == "version 1"
    assert (primary / "blob").read_bytes() == b"data"


def test_cross_volume_mac_clone_never_invokes_cp(tmp_path, monkeypatch):
    source = tmp_path / "dependency"
    source.write_text("data")
    monkeypatch.setattr(env.sys, "platform", "darwin")
    original = Path.stat

    def different_volume(path, **kwargs):
        info = original(path, **kwargs)
        if path == source:
            return os.stat_result((info.st_mode, info.st_ino, info.st_dev + 1, *info[3:]))
        return info

    monkeypatch.setattr(Path, "stat", different_volume)
    monkeypatch.setattr(env.subprocess, "run", lambda *a, **kw: pytest.fail("cp would silently copy"))
    with pytest.raises(ValueError, match="different volumes"):
        env._install(source, tmp_path / "dest", "cow_clone_paths", "skip")


@pytest.mark.parametrize("fallback", [None, "skip", "copy"])
def test_failed_clone_leaves_no_partial_tree(checkout, tmp_path, monkeypatch, fallback):
    primary, _ = checkout
    (primary / ".venv").mkdir()
    (primary / ".venv/lib").write_text("original")

    def fail(src, dest):
        dest.mkdir()
        (dest / "partial").touch()
        raise OSError("unsupported filesystem")

    monkeypatch.setattr(env, "_clone", fail)
    settings = 'cow_clone_paths = [".venv"]'
    if fallback:
        settings += f'\ncow_fallback = "{fallback}"'
    tree, result = create(checkout, settings, root_dir=tmp_path)
    assert not result["cow_cloned"] and not list(tree.glob(".dcp-hydrate-*"))
    if fallback == "copy":
        assert result["copied"] == [".venv"] and not result["skipped"]
        assert not (tree / ".venv").is_symlink() and not (tree / ".venv/partial").exists()
        (tree / ".venv/lib").write_text("changed")
        assert (primary / ".venv/lib").read_text() == "original"
    else:
        assert result["skipped"] == [{"path": ".venv", "reason": "CoW clone unavailable: unsupported filesystem"}]
        assert not os.path.lexists(tree / ".venv")


def test_readonly_sharing_validates_every_entry(checkout, tmp_path):
    primary, _ = checkout
    data = primary / "data"
    data.mkdir()
    (data / "sample").write_text("value")
    writable = primary / "writable"
    writable.mkdir()
    (writable / "item").write_text("unchanged")
    (data / "sample").chmod(0o444)
    data.chmod(0o555)
    writable.chmod(0o555)
    try:
        tree, result = create(checkout, 'shared_readonly_paths = ["data", "writable", "missing"]', root_dir=tmp_path)
        if os.access(data, os.W_OK):  # Privileged users can bypass mode bits.
            assert not result["shared"]
        else:
            assert result["shared"] == ["data"]
            assert (tree / "data").is_symlink() and (tree / "data").resolve() == data
            assert not os.access(tree / "data/sample", os.W_OK)
        assert not os.path.lexists(tree / "writable")
        assert "read-only" in next(s["reason"] for s in result["skipped"] if s["path"] == "writable")
        assert any(s["path"] == "missing" for s in result["skipped"])
        assert (writable / "item").stat().st_mode & 0o200
    finally:
        data.chmod(0o755)
        writable.chmod(0o755)


@pytest.mark.parametrize("kind", ["copy_paths", "cow_clone_paths", "shared_readonly_paths"])
def test_unsafe_sources_never_materialize(checkout, tmp_path, kind):
    primary, _ = checkout
    outside = tmp_path / "private"
    outside.write_text("secret")
    (primary / "escape").symlink_to(outside)
    (primary / "parent").symlink_to(tmp_path)
    (primary / "nested").mkdir()
    (primary / "nested/link").symlink_to(outside)
    (primary / "reentry").mkdir()
    (primary / "reentry/data").touch()
    (primary / "reentry/link").symlink_to("../reentry/data")
    (primary / "meta/.git").mkdir(parents=True)
    (primary / "README.md").write_text("local edit")
    paths = ["", ".", "..", "../private", str(outside), "a/../escape", ".git", ".GIT/config", "meta/.git",
             "escape", "parent/private", "nested", "reentry", "meta", "README.md"]
    tree, result = create(checkout, f'{kind} = {json.dumps(paths)}', root_dir=tmp_path)
    assert [item["path"] for item in result["skipped"]] == paths
    assert all(item["reason"] for item in result["skipped"])
    assert "tracked" in result["skipped"][-1]["reason"]
    assert (tree / "README.md").read_text() == "# demo\n"
    assert (primary / "README.md").read_text() == "local edit"
    assert (tree / ".git").read_text().startswith("gitdir:")
    assert outside.read_text() == "secret"
    assert {p.name for p in tree.iterdir()} == {".git", "README.md"}


def test_destination_symlinks_collisions_and_tracked_deletion(checkout, tmp_path):
    primary, _ = checkout
    tree, _ = create(checkout, "", root_dir=tmp_path)
    (primary / "dir").mkdir()
    (primary / "dir/file").write_text("new")
    (tree / "dir").symlink_to(tmp_path)
    (primary / "existing").write_text("new")
    (tree / "existing").write_text("keep")
    (tree / "absent").touch()
    _git(tree, "add", "absent")
    (tree / "absent").unlink()
    (primary / "absent").mkdir()
    (primary / "absent/child").touch()
    paths = ["dir/file", "existing", "absent", "absent/child"]
    result = env.hydrate(primary, tree, {"copy_paths": paths}, _git_bytes)
    assert len(result["skipped"]) == 4 and not result["copied"]
    assert not (tmp_path / "file").exists()
    assert (tree / "existing").read_text() == "keep"
    assert not (tree / "absent").exists()


@pytest.mark.parametrize("setting", ['copy_paths = "file"', 'cow_fallback = "symlink"', 'root_dir = ".git/wt"',
                                     'root_dir = "../outside"', 'shared_readonly_paths = [1]'])
def test_invalid_configuration_precedes_worktree_add(checkout, setting):
    with pytest.raises(ValueError):
        create(checkout, setting)
    assert not _git(checkout[0], "branch", "--list", "dcp/test")


@pytest.mark.parametrize("flag", ["--root", "--worktree-dir"])
def test_create_cli_disable_preserves_explicit_root(checkout, tmp_path, capsys, flag):
    primary, registry = checkout
    (primary / ".dcp.toml").write_text('[worktree]\nroot_dir = "default"\ncopy_paths = ["file"]')
    (primary / "file").write_text("private")
    assert main(["worktree", "create", "demo", "--project", "demo", "--no-fetch", "--mirrors-file",
                 str(registry), flag, str(tmp_path), "--no-hydrate"]) == 0
    result = json.loads(capsys.readouterr().out)
    tree = Path(result["worktree_path"])
    assert tree.parent == tmp_path and not (tree / "file").exists()
    assert result["hydration"] == {"disabled": True, "copied": [], "cow_cloned": [], "skipped": [], "shared": []}


@pytest.mark.parametrize("disabled", [False, True])
def test_claim_creates_hydrated_bound_worktree(checkout, tmp_path, capsys, disabled):
    primary, _ = checkout
    (primary / ".dcp.toml").write_text('[worktree]\nroot_dir = ".trees"\ncopy_paths = [".env.local"]')
    (primary / ".env.local").write_text("value")
    app = make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec("T-1", "Make a change"))
    args = ["--db", str(app.db.path), "task", "claim", "--project", "demo", "--id", "T-1",
            "--owner", "author", "--harness", "human"]
    assert main([*args, "--no-hydrate"]) == 2
    assert json.loads(capsys.readouterr().err)["code"] == "usage_error"
    assert main([*args, "--worktree", "--no-fetch", *(["--no-hydrate"] if disabled else [])]) == 0
    result = json.loads(capsys.readouterr().out)
    tree = Path(result["worktree_path"])
    assert tree.parent == primary / ".trees"
    assert result["claim_bound"] and read_local_claim_state(tree)["claim_token"] == result["task"]["claim_token"]
    assert result["hydration"]["disabled"] is disabled
    assert result["hydration"]["copied"] == ([] if disabled else [".env.local"])
    assert (tree / ".env.local").exists() is not disabled
