"""Tests for opt-in PEP 405 Python virtual environment CoW hydration and relocation."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import venv

import pytest

from dcp.cli import worktree_env as env
from dcp.cli.workspace_guard import create_worktree, register_local_mirror
from test_guide_worktree_ux import _git, _init_bare_and_mirror


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DCP_MIRRORS_FILE", str(tmp_path / "local_mirrors.json"))
    monkeypatch.delenv("DCP_CONFIG", raising=False)
    _, primary = _init_bare_and_mirror(tmp_path)
    (primary / "src" / "demo_pkg").mkdir(parents=True)
    (primary / "src" / "demo_pkg" / "__init__.py").write_text('WHO = "from-primary"\n', encoding="utf-8")
    (primary / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (primary / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    _git(primary, "add", "src", "uv.lock", ".gitignore")
    _git(primary, "commit", "-m", "add package and lockfile")
    _git(primary, "push", "origin", "main")
    registry = tmp_path / "local_mirrors.json"
    register_local_mirror("demo", primary, registry_path=registry)
    monkeypatch.chdir(tmp_path)
    return primary, registry


def _build_real_venv(primary: Path) -> Path:
    venv_dir = primary / ".venv"
    venv.EnvBuilder(symlinks=True, with_pip=False).create(venv_dir)
    sp = next((venv_dir / "lib").glob("python*/site-packages"))
    (sp / "demo_pkg.pth").write_text(f"{(primary / 'src').resolve()}\n", encoding="utf-8")
    (sp / "__editable___demo_finder.py").write_text(
        f'MAPPING = {{"demo_pkg": "{(primary / "src").resolve()}"}}\n', encoding="utf-8"
    )
    dist = sp / "demo_pkg-0.1.0.dist-info"
    dist.mkdir()
    (dist / "direct_url.json").write_text(
        json.dumps({"url": primary.resolve().as_uri(), "dir_info": {"editable": True}}) + "\n",
        encoding="utf-8",
    )
    tool = venv_dir / "bin" / "demo-tool"
    tool.write_text(
        f"#!{venv_dir.resolve() / 'bin' / 'python'}\n"
        "import demo_pkg, sys\n"
        "print(demo_pkg.WHO, sys.prefix)\n",
        encoding="utf-8",
    )
    tool.chmod(0o755)
    return venv_dir


def test_real_venv_hydration_relocates_scripts_and_editable_without_mutating_primary(checkout, tmp_path: Path):
    primary, registry = checkout
    primary_venv = _build_real_venv(primary)
    primary_pth_before = next((primary_venv / "lib").glob("python*/site-packages/demo_pkg.pth")).read_text()
    primary_tool_before = (primary_venv / "bin" / "demo-tool").read_text()
    primary_activate_before = (primary_venv / "bin" / "activate").read_text()

    # Mutate primary uv.lock locally (uncommitted) to test lockfile divergence detection.
    (primary / "uv.lock").write_text("version = 2\n", encoding="utf-8")

    (primary / ".dcp.toml").write_text(
        'project = "demo"\n[worktree]\npython_venv = ".venv"\ncow_fallback = "copy"\n',
        encoding="utf-8",
    )
    receipt = create_worktree("V-1", project_id="demo", root_dir=tmp_path, registry_path=registry, fetch=False)
    wt = Path(receipt["worktree_path"])
    hyd = receipt["hydration"]
    assert not hyd["skipped"], hyd
    assert hyd["python_venv"]["path"] == ".venv"
    assert hyd["python_venv"]["outcome"] in ("cow_cloned", "copied")
    assert hyd["python_venv"]["scripts_relocated"] >= 2
    assert hyd["python_venv"]["editable_relocated"] == 3
    assert hyd["python_venv"]["lockfiles_changed"] == ["uv.lock"]

    # Modify package inside worktree only and verify relocated tool imports worktree code.
    (wt / "src" / "demo_pkg" / "__init__.py").write_text('WHO = "from-worktree"\n', encoding="utf-8")
    wt_out = subprocess.check_output([str(wt / ".venv" / "bin" / "demo-tool")], text=True).strip()
    assert wt_out.startswith("from-worktree ")
    assert str((wt / ".venv").resolve()) in wt_out

    # Primary venv and imports remain completely untouched.
    pri_out = subprocess.check_output([str(primary_venv / "bin" / "demo-tool")], text=True).strip()
    assert pri_out.startswith("from-primary ")
    assert next((primary_venv / "lib").glob("python*/site-packages/demo_pkg.pth")).read_text() == primary_pth_before
    assert (primary_venv / "bin" / "demo-tool").read_text() == primary_tool_before
    assert (primary_venv / "bin" / "activate").read_text() == primary_activate_before
    wt_direct = json.loads(
        next((wt / ".venv" / "lib").glob("python*/site-packages/demo_pkg-0.1.0.dist-info/direct_url.json")).read_text()
    )
    assert wt_direct["url"] == wt.resolve().as_uri()


def test_python_venv_rejects_malicious_external_symlinks_and_missing_pyvenv_cfg(checkout, tmp_path: Path):
    primary, registry = checkout
    outside_secret = tmp_path / "outside-secret"
    outside_secret.write_text("top-secret", encoding="utf-8")
    outside_exec = tmp_path / "outside-exec"
    outside_exec.write_text("#!/bin/sh\necho pwn\n", encoding="utf-8")
    outside_exec.chmod(0o755)

    # Case 1: missing pyvenv.cfg
    (primary / ".fake-venv").mkdir()
    (primary / ".dcp.toml").write_text('project = "demo"\n[worktree]\npython_venv = ".fake-venv"\n', encoding="utf-8")
    r1 = create_worktree("V-bad1", project_id="demo", root_dir=tmp_path, registry_path=registry, fetch=False)
    assert "pyvenv.cfg" in r1["hydration"]["skipped"][0]["reason"]
    assert not (Path(r1["worktree_path"]) / ".fake-venv").exists()

    # Case 2: real venv tainted with an external symlink in lib/
    venv_dir = _build_real_venv(primary)
    (venv_dir / "lib" / "escape").symlink_to(outside_secret)
    (primary / ".dcp.toml").write_text(
        'project = "demo"\n[worktree]\npython_venv = ".venv"\ncow_fallback = "copy"\n',
        encoding="utf-8",
    )
    r2 = create_worktree("V-bad2", project_id="demo", root_dir=tmp_path, registry_path=registry, fetch=False)
    assert "unsafe symlink" in r2["hydration"]["skipped"][0]["reason"]
    assert not (Path(r2["worktree_path"]) / ".venv").exists()
    (venv_dir / "lib" / "escape").unlink()

    # Case 3: external symlink in bin/ named python-evil pointing OUTSIDE pyvenv.cfg home
    (venv_dir / "bin" / "python-evil").symlink_to(outside_exec)
    r3 = create_worktree("V-bad3", project_id="demo", root_dir=tmp_path, registry_path=registry, fetch=False)
    assert "unsafe symlink" in r3["hydration"]["skipped"][0]["reason"]
    assert not (Path(r3["worktree_path"]) / ".venv").exists()
    (venv_dir / "bin" / "python-evil").unlink()

    # Case 4: external non-python executable in bin/
    (venv_dir / "bin" / "other-tool").symlink_to(outside_exec)
    r4 = create_worktree("V-bad4", project_id="demo", root_dir=tmp_path, registry_path=registry, fetch=False)
    assert "unsafe symlink" in r4["hydration"]["skipped"][0]["reason"]
    assert not (Path(r4["worktree_path"]) / ".venv").exists()


@pytest.mark.parametrize("fallback", ["skip", "copy"])
def test_python_venv_cow_fallback_skip_and_copy(checkout, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fallback: str):
    primary, registry = checkout
    _build_real_venv(primary)

    def fail_clone(src, dst):
        dst.mkdir()
        (dst / "partial").touch()
        raise OSError("filesystem lacks CoW")

    monkeypatch.setattr(env, "_clone", fail_clone)
    (primary / ".dcp.toml").write_text(
        f'project = "demo"\n[worktree]\npython_venv = ".venv"\ncow_fallback = "{fallback}"\n',
        encoding="utf-8",
    )
    receipt = create_worktree(f"V-fb-{fallback}", project_id="demo", root_dir=tmp_path, registry_path=registry, fetch=False)
    wt = Path(receipt["worktree_path"])
    assert not list(wt.glob(".dcp-hydrate-venv-*"))
    if fallback == "skip":
        assert "CoW clone unavailable" in receipt["hydration"]["skipped"][0]["reason"]
        assert not (wt / ".venv").exists()
    else:
        assert receipt["hydration"]["copied"] == [".venv"]
        assert receipt["hydration"]["python_venv"]["outcome"] == "copied"
        assert (wt / ".venv" / "pyvenv.cfg").is_file()


@pytest.mark.parametrize("bad", ['python_venv = 123', 'python_venv = "../outside"', 'python_venv = ".git/venv"'])
def test_invalid_python_venv_config_fails_before_worktree_add(checkout, tmp_path: Path, bad: str):
    primary, registry = checkout
    (primary / ".dcp.toml").write_text(f'project = "demo"\n[worktree]\n{bad}\n', encoding="utf-8")
    with pytest.raises(ValueError):
        create_worktree("V-inv", project_id="demo", root_dir=tmp_path, registry_path=registry, fetch=False)
    assert not _git(primary, "branch", "--list", "dcp/v-inv")
