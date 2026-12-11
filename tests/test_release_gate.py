"""Exercise the release CLI against disposable archives and Git repositories."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import zipfile

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/release_gate.py"
ASSET = "dcp/server/ui/assets/nested/app.js"
VERSION = "1.2.3"


def gate(*args, success=True):
    result = subprocess.run([sys.executable, SCRIPT, *args], text=True, capture_output=True, timeout=20)
    if success:
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)
    assert result.returncode == 1, result
    assert "release gate failed:" in result.stderr, result.stderr
    return result.stderr


@pytest.fixture
def artifacts(tmp_path):
    repo = tmp_path / "repo"
    asset = repo / "src" / ASSET
    asset.parent.mkdir(parents=True)
    asset.write_bytes(b"export {}")
    (repo / "src/dcp/__init__.py").write_text(f"__version__ = '{VERSION}'")
    # A bytecode cache or Finder metadata file in the source checkout is not a shipping asset.
    cache = asset.parent / "__pycache__"
    cache.mkdir()
    (cache / "cached.pyc").touch()
    (asset.parent / ".DS_Store").touch()
    project = f"[project]\nversion = '{VERSION}'\n".encode()
    (repo / "pyproject.toml").write_bytes(project)
    license_text = (ROOT / "LICENSE").read_bytes()
    return repo, {
        "wheel": {"sample.dist-info/licenses/LICENSE": license_text,
                  "sample.dist-info/METADATA": f"Version: {VERSION}\n".encode(), ASSET: asset.read_bytes()},
        "sdist": {"LICENSE": license_text, "pyproject.toml": project, "src/" + ASSET: asset.read_bytes()},
    }


def check(artifacts, *options, success=True):
    repo, members = artifacts
    wheel = repo.parent / "sample.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, data in members["wheel"].items():
            archive.writestr(name, data)
    sdist = repo.parent / "sample.tar.gz"
    with tarfile.open(sdist, "w:gz") as archive:
        for name, data in members["sdist"].items():
            info = tarfile.TarInfo("sample/" + name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return gate("check-artifacts", "--repo", repo, "--wheel", wheel, "--sdist", sdist, *options, success=success)


def test_artifacts_pass(artifacts):
    report = check(artifacts)
    assert report["version"] == VERSION
    assert report["wheel"] == report["sdist"] == {"files": 3, "ui_assets": 1, "license": "MIT"}


@pytest.mark.parametrize("kind", ["wheel", "sdist"])
@pytest.mark.parametrize("problem", ["missing_license", "fake_license", "asset", "changed_asset", "machine", "private_key",
                                     "non_utf8_machine", "non_utf8_term", "pyc", "cache", "dotenv", "content_term",
                                     "filename_term"])
def test_artifacts_reject_problems(artifacts, kind, problem, tmp_path):
    members = artifacts[1][kind]
    license_key = next(key for key in members if key.endswith("LICENSE"))
    terms = tmp_path / "forbidden"
    terms.write_text("unused\nInternal-Name\n")
    options = ["--forbidden-term", "another", "--forbidden-term", "private-alias", "--forbidden-terms-file", terms]
    if problem == "missing_license":
        del members[license_key]
    elif problem == "fake_license":
        members[license_key] = b"MIT License"
    elif problem == "changed_asset":
        members[next(key for key in members if key.endswith(ASSET))] = b"truncated"
    elif problem == "asset":
        del members[next(key for key in members if key.endswith(ASSET))]
        members["decoy/" + ASSET] = b"asset at wrong path"
    else:
        home_bytes = str(Path("/", "Users", "someone")).encode()
        name, data = {
            "machine": ("sample.txt", home_bytes),
            "non_utf8_machine": ("latin1.txt", b"\xa9 2026 " + home_bytes + b"/repo"),
            "non_utf8_term": ("latin1.txt", b"\xa9 2026 Internal-Name"),
            "private_key": ("sample.txt", b"-----BEGIN " + b"OPENSSH PRIVATE KEY-----"),
            "pyc": ("module.pyc", b"x"),
            "cache": ("nested/__pycache__/file", b"x"),
            "dotenv": ("dir/.env", b"x"),
            "content_term": ("sample.txt", b"some INTERNAL-name appears here"),
            "filename_term": ("docs/PRIVATE-ALIAS.txt", b""),
        }[problem]
        members[name] = data
    assert ("sample.whl" if kind == "wheel" else "sample.tar.gz") in check(artifacts, *options, success=False)


@pytest.mark.parametrize("kind", ["wheel", "sdist"])
@pytest.mark.parametrize("attack", ["traversal", "absolute", "backslash", "duplicate", "symlink"])
def test_artifacts_reject_archive_safety_attacks(artifacts, kind, attack):
    repo, members = artifacts
    wheel = repo.parent / "sample.whl"
    sdist = repo.parent / "sample.tar.gz"

    with zipfile.ZipFile(wheel, "w") as archive:
        for name, data in members["wheel"].items():
            archive.writestr(name, data)
        if kind == "wheel":
            if attack == "traversal":
                archive.writestr("../evil.txt", b"x")
            elif attack == "absolute":
                archive.writestr("/evil.txt", b"x")
            elif attack == "backslash":
                archive.writestr("..\\evil.txt", b"x")
            elif attack == "duplicate":
                archive.writestr(ASSET, members["wheel"][ASSET])
            elif attack == "symlink":
                info = zipfile.ZipInfo("link.txt")
                info.external_attr = 0o120777 << 16
                archive.writestr(info, b"target")

    with tarfile.open(sdist, "w:gz") as archive:
        for name, data in members["sdist"].items():
            info = tarfile.TarInfo("sample/" + name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        if kind == "sdist":
            if attack == "traversal":
                info = tarfile.TarInfo("sample/../evil.txt")
                info.size = 1
                archive.addfile(info, io.BytesIO(b"x"))
            elif attack == "absolute":
                info = tarfile.TarInfo("/evil.txt")
                info.size = 1
                archive.addfile(info, io.BytesIO(b"x"))
            elif attack == "backslash":
                info = tarfile.TarInfo("sample/..\\evil.txt")
                info.size = 1
                archive.addfile(info, io.BytesIO(b"x"))
            elif attack == "duplicate":
                info = tarfile.TarInfo("sample/src/" + ASSET)
                data = members["sdist"]["src/" + ASSET]
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            elif attack == "symlink":
                info = tarfile.TarInfo("sample/link.txt")
                info.type = tarfile.SYMTYPE
                info.linkname = "LICENSE"
                archive.addfile(info)

    err = gate("check-artifacts", "--repo", repo, "--wheel", wheel, "--sdist", sdist, success=False)
    assert ("sample.whl" if kind == "wheel" else "sample.tar.gz") in err or "unsupported archive member" in err


@pytest.mark.parametrize("component", ["runtime", "wheel", "sdist"])
def test_artifacts_reject_versions(artifacts, component):
    repo, members = artifacts
    if component == "runtime":
        (repo / "src/dcp/__init__.py").write_text("__version__ = '2.0'")
    elif component == "wheel":
        members["wheel"]["sample.dist-info/METADATA"] = b"Version: 2.0\n"
    else:
        members["sdist"]["pyproject.toml"] = b"[project]\nversion='2.0'"
    assert "version" in check(artifacts, success=False)


def test_export_discards_history_and_preserves_only_head(tmp_path, monkeypatch):
    repo = tmp_path / "source"
    repo.mkdir()
    dest = tmp_path / "export"
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(cwd, *args):
        return subprocess.check_output(["git", "-C", cwd, *args], text=True).strip()

    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Source Author")
    git(repo, "config", "user.email", "source@example.invalid")
    (repo / "old-internal-name").write_text("historical secret")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "old-internal-name")
    old_commit = git(repo, "rev-parse", "HEAD")
    old_blob = git(repo, "rev-parse", "HEAD:old-internal-name")
    git(repo, "tag", "old-internal-name")
    git(repo, "rm", "old-internal-name")
    (repo / "public").write_text("release snapshot")
    (repo / "public").chmod(0o755)
    (repo / "link").symlink_to("public")
    (repo / ".gitignore").write_text("public\n")
    git(repo, "add", "-f", ".")
    git(repo, "commit", "-m", "public sources")
    (repo / "public").write_text("uncommitted")
    (repo / "untracked").touch()
    args = ("export-clean-history", "--repo", repo, "--output", dest, "--tag", "v1.0.0",
            "--message", "Public release", "--author-name", "Release Team", "--author-email", "team@example.invalid")
    dest.mkdir()
    sentinel = dest / "keep"
    sentinel.touch()
    assert "empty directory" in gate(*args, success=False)
    assert sentinel.exists()
    assert "exited" in gate(*args, "--force", "--tag", "bad tag", success=False)
    assert sentinel.exists()
    report = gate(*args, "--force")
    assert report == {"commit_sha": git(dest, "rev-parse", "HEAD"), "commit_count": 1,
                      "file_count": 3, "tag": "v1.0.0"}
    assert git(dest, "rev-list", "--count", "--all") == "1"
    assert git(dest, "rev-list", "--parents", "HEAD") == report["commit_sha"]
    assert git(dest, "symbolic-ref", "--short", "HEAD") == "main"
    assert git(dest, "tag") == "v1.0.0"
    assert git(dest, "rev-parse", "v1.0.0^{tree}") == git(repo, "rev-parse", "HEAD^{tree}")
    assert git(dest, "log", "-1", "--format=%an <%ae>: %s") == "Release Team <team@example.invalid>: Public release"
    assert not (dest / "untracked").exists() and not sentinel.exists()
    assert (dest / "public").read_text() == "release snapshot" and (dest / "link").is_symlink()
    for listing in (git(dest, "log", "--all", "--format=fuller"), git(dest, "rev-list", "--all", "--objects")):
        assert not any(secret in listing for secret in ("old-internal-name", old_commit, old_blob))
    for oid in (old_commit, old_blob):
        assert subprocess.run(["git", "-C", dest, "cat-file", "-e", oid]).returncode != 0
    assert "overlaps source" in gate(*args, "--force", "--output", repo, success=False)
    link_out = tmp_path / "link-export"
    link_out.symlink_to(tmp_path / "target-dir")
    assert "symlink" in gate("export-clean-history", "--repo", repo, "--output", link_out, success=False)
    # Linked worktree: rejecting output inside bare common dir must not pre-create subdirectories inside it.
    bare = tmp_path / "bare.git"
    git(repo, "clone", "--bare", str(repo), str(bare))
    wt = tmp_path / "linked-wt"
    git(bare, "worktree", "add", str(wt), "main")
    nested_bad = bare / "should-not-be-created" / "out"
    assert "overlaps source" in gate("export-clean-history", "--repo", wt, "--output", nested_bad, success=False)
    assert not (bare / "should-not-be-created").exists()
    assert (repo / "public").read_text() == "uncommitted"


def test_export_exclude_path_and_tree_hygiene_scan(tmp_path, monkeypatch):
    repo = tmp_path / "source"
    repo.mkdir()
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(cwd, *args):
        return subprocess.check_output(["git", "-C", cwd, *args], text=True).strip()

    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Source Author")
    git(repo, "config", "user.email", "source@example.invalid")
    (repo / ".dcp.toml").write_text('project = "internal"\n')
    (repo / "README.md").write_text("# Clean public readme\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "init")

    dest = tmp_path / "public-out"
    report = gate("export-clean-history", "--repo", repo, "--output", dest,
                  "--exclude-path", ".dcp.toml", "--forbidden-term", "internal")
    assert report["file_count"] == 1
    assert not (dest / ".dcp.toml").exists()
    assert (dest / "README.md").is_file()

    # Forbidden term in kept file fails export cleanly
    err = gate("export-clean-history", "--repo", repo, "--output", dest, "--force", "--forbidden-term", "readme", success=False)
    assert "forbidden term" in err

    # Machine-local path in exported file fails export cleanly
    (repo / "leak.txt").write_text("path=" + "/" + "Users" + "/alice/repo\n")
    git(repo, "add", "leak.txt")
    git(repo, "commit", "-m", "add leak")
    err_path = gate("export-clean-history", "--repo", repo, "--output", dest, "--force", success=False)
    assert "machine-local path" in err_path

