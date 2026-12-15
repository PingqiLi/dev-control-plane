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


def test_python_venv_rejects_broad_home_and_non_python_exec_and_supports_homebrew_chain(
    checkout, tmp_path: Path
):
    from dcp.cli import worktree_venv as wv

    primary, registry = checkout

    # 1. Broad system roots and HOME itself must be rejected as pyvenv.cfg home
    for broad in ("/", "/usr", "/usr/bin", "/bin", "/opt", str(Path.home())):
        if not Path(broad).is_dir():
            continue
        vdir = tmp_path / f"broad-{abs(hash(broad))}"
        vdir.mkdir()
        (vdir / "pyvenv.cfg").write_text(f"home = {broad}\n", encoding="utf-8")
        with pytest.raises(ValueError, match="broad system or user root"):
            wv._parse_pyvenv_home(vdir)

    # 2. Fake Homebrew/uv toolchain layout:
    #    home_raw = toolchain/opt/bin
    #    opt/bin/python3.12 -> ../../Frameworks/Python.framework/Resources/Python.app/Contents/MacOS/Python
    #    .venv/bin/python -> <opt/bin/python3.12>
    #    .venv/bin/python3 -> python (relative chain inside bin/)
    toolchain = tmp_path / "toolchain"
    fw_bin = toolchain / "Frameworks" / "Python.framework" / "Resources" / "Python.app" / "Contents" / "MacOS" / "Python"
    fw_bin.parent.mkdir(parents=True)
    fw_bin.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    fw_bin.chmod(0o755)

    opt_bin = toolchain / "opt" / "bin"
    opt_bin.mkdir(parents=True)
    (opt_bin / "python3.12").symlink_to(fw_bin)

    # Non-python executable inside the same opt_bin must still be rejected!
    sh_bin = opt_bin / "sh"
    sh_bin.write_text("#!/bin/sh\necho sh\n", encoding="utf-8")
    sh_bin.chmod(0o755)

    vdir = primary / ".venv-hb"
    (vdir / "bin").mkdir(parents=True)
    (vdir / "pyvenv.cfg").write_text(f"home = {opt_bin}\n", encoding="utf-8")
    (vdir / "bin" / "python").symlink_to(opt_bin / "python3.12")
    (vdir / "bin" / "python3").symlink_to("python")

    # Chained Homebrew-style symlinks pass validation cleanly
    wv._check_venv_tree(vdir.resolve(), primary.resolve(), env._internal_link)

    # Symlink named python-x pointing to non-python executable `sh` is rejected
    (vdir / "bin" / "python-x").symlink_to(sh_bin)
    with pytest.raises(ValueError, match="unsafe symlink"):
        wv._check_venv_tree(vdir.resolve(), primary.resolve(), env._internal_link)
    (vdir / "bin" / "python-x").unlink()

    # Relative escape symlink out of bin/ is rejected
    (vdir / "bin" / "python-esc").symlink_to("../../outside")
    with pytest.raises(ValueError, match="unsafe symlink"):
        wv._check_venv_tree(vdir.resolve(), primary.resolve(), env._internal_link)


def test_python_venv_relocates_unresolved_prefix_long_space_shebang_and_editable_boundary(
    checkout, tmp_path: Path
):
    from dcp.cli import worktree_venv as wv

    primary, registry = checkout
    venv_dir = _build_real_venv(primary)

    # Create a symlinked alias for primary to simulate unresolved vs resolved prefixes
    primary_alias = tmp_path / "alias-primary"
    primary_alias.symlink_to(primary)
    tool_alias = venv_dir / "bin" / "alias-tool"
    tool_alias.write_text(
        f"#!{primary_alias / '.venv' / 'bin' / 'python'}\n"
        "import demo_pkg, sys\n"
        "print('alias-ok', demo_pkg.WHO, sys.prefix)\n",
        encoding="utf-8",
    )
    tool_alias.chmod(0o755)

    # Add sibling prefix directory references in __editable__*.py
    sp = next((venv_dir / "lib").glob("python*/site-packages"))
    primary_resolved = str(primary.resolve())
    (sp / "__editable___boundary.py").write_text(
        f'A = "{primary_resolved}/src"\n'
        f'B = "{primary_resolved}-plugin/src"\n'
        f'C = "/prefix{primary_resolved}/src"\n'
        f'D = "{primary_resolved}"\n',
        encoding="utf-8",
    )

    # Hydrate into a destination path with spaces and length > 120 bytes
    long_root = tmp_path / ("worktree with spaces " + "x" * 95)
    long_root.mkdir()
    wt = long_root / "wt-target"
    _git(primary, "worktree", "add", "-b", "dcp/space-long", str(wt), "origin/main")

    info = wv.hydrate_python_venv(
        primary_alias,
        wt,
        ".venv",
        cow_fallback="copy",
        git=lambda repo, *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, check=False),
        relative_fn=env._relative,
        internal_link_fn=env._internal_link,
        clone_fn=env._clone,
    )
    assert info["scripts_relocated"] >= 3

    # Rewritten shebangs must use POSIX `#!/bin/sh\n'''exec' ...` wrapper and execute cleanly
    rewritten_tool = (wt / ".venv" / "bin" / "demo-tool").read_text(encoding="utf-8")
    assert rewritten_tool.startswith("#!/bin/sh\n'''exec' '")
    rewritten_alias = (wt / ".venv" / "bin" / "alias-tool").read_text(encoding="utf-8")
    assert rewritten_alias.startswith("#!/bin/sh\n'''exec' '")
    assert str(primary_alias) not in rewritten_alias

    (wt / "src" / "demo_pkg" / "__init__.py").write_text('WHO = "from-space-wt"\n', encoding="utf-8")
    out1 = subprocess.check_output([str(wt / ".venv" / "bin" / "demo-tool")], text=True).strip()
    out2 = subprocess.check_output([str(wt / ".venv" / "bin" / "alias-tool")], text=True).strip()
    assert out1.startswith("from-space-wt ")
    assert out2.startswith("alias-ok from-space-wt ")

    # Boundary-aware replacement in __editable__*.py must NOT touch sibling `-plugin` or `/prefix...`
    wt_resolved = str(wt.resolve())
    editable_text = next((wt / ".venv" / "lib").glob("python*/site-packages/__editable___boundary.py")).read_text()
    assert f'A = "{wt_resolved}/src"' in editable_text
    assert f'B = "{primary_resolved}-plugin/src"' in editable_text
    assert f'C = "/prefix{primary_resolved}/src"' in editable_text
    assert f'D = "{wt_resolved}"' in editable_text
