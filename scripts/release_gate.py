"""Offline release checks for Dev Control Plane. See each subcommand's --help."""
import argparse
from contextlib import contextmanager
from email.parser import BytesParser
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
from urllib.request import ProxyHandler, build_opener
import zipfile


def require(condition, message):
    if not condition:
        raise ValueError(message)


def run(args, cwd, env=None, expected=0):
    proc = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=150)
    if proc.returncode != expected:
        raise ValueError(f"{shlex.join(map(str, args))} exited {proc.returncode}: "
                         f"{(proc.stderr or proc.stdout).strip()}")
    return (proc.stderr if expected else proc.stdout).strip()


ASSETS = Path("dcp/server/ui/assets")
HOME_PATH = re.compile(r"/(?:users|home)/", re.I)
PRIVATE_KEY = re.compile(rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----", re.I)

# Normalize wrapping and capitalization while checking the entire grant and disclaimer.
MIT_TERMS = " ".join("""Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.""".lower().split())


def artifact_members(path, wheel):
    if wheel:
        with zipfile.ZipFile(path) as archive:
            for item in archive.infolist():
                mode = item.external_attr >> 16
                require(not stat.S_IFMT(mode) or stat.S_ISREG(mode) or stat.S_ISDIR(mode),
                        f"{path.name}: unsupported archive member {item.filename}")
                yield item.filename, None if item.is_dir() else archive.read(item)
    else:
        with tarfile.open(path, "r:gz") as archive:
            for item in archive:
                require(item.isfile() or item.isdir(), f"unsupported archive member {item.name}")
                yield item.name, archive.extractfile(item).read() if item.isfile() else None


def inspect_artifact(path, wheel, assets, version, terms):
    wanted = {str(asset if wheel else Path("src") / asset): source for asset, source in assets.items()}
    seen, licenses, metadata, roots = set(), [], [], set()
    for name, data in artifact_members(path, wheel):
        require("\\" not in name, f"{path.name}: invalid archive path {name}")
        member = PurePosixPath(name)
        require(member.parts and not member.is_absolute() and ".." not in member.parts,
                f"{path.name}: invalid archive path {name}")
        parts = member.parts
        if not wheel:
            roots.add(parts[0])
            require(data is None or len(parts) > 1, f"{path.name}: invalid sdist member {name}")
            member = PurePosixPath(*parts[1:])
        folded = [part.casefold() for part in parts]
        require("__pycache__" not in folded and ".env" not in folded and
                not any(part.endswith(".pyc") for part in folded), f"{path.name}: unwanted {name}")
        scan_text = (data or b"").decode("utf-8", errors="replace")
        for value in ("/" + name.casefold(), scan_text.casefold()):
            require(not HOME_PATH.search(value), f"{path.name}: machine-local path in {name}")
            require(not any(term in value for term in terms), f"{path.name}: forbidden term in {name}")
        require(not PRIVATE_KEY.search(name.encode()) and not PRIVATE_KEY.search(data or b""),
                f"{path.name}: private key in {name}")
        if data is None:
            continue
        require(str(member) not in seen, f"{path.name}: duplicate {name}")
        seen.add(str(member))
        if str(member) in wanted:
            require(data == wanted[str(member)].read_bytes(), f"{path.name}: changed UI asset {name}")
        if (member == PurePosixPath("LICENSE") or
                (wheel and re.fullmatch(r"[^/]+\.dist-info/(?:licenses/)?LICENSE", str(member)))):
            try:
                license_raw = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(f"{path.name}: non-UTF-8 LICENSE {name}") from exc
            license_text = " ".join(license_raw.lower().split())
            licenses.append(MIT_TERMS in license_text)
        if wheel and re.fullmatch(r"[^/]+\.dist-info/METADATA", str(member)):
            metadata.append(BytesParser().parsebytes(data, headersonly=True).get_all("Version", []))
        if not wheel and str(member) == "pyproject.toml":
            try:
                pyproject_raw = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(f"{path.name}: non-UTF-8 pyproject.toml") from exc
            require(tomllib.loads(pyproject_raw)["project"]["version"] == version, "sdist version mismatch")
    require(licenses and all(licenses), f"{path.name}: missing or invalid MIT LICENSE")
    if wheel:
        require(metadata == [[version]], f"{path.name}: wheel metadata version mismatch")
    else:
        require(len(roots) == 1 and "pyproject.toml" in seen, f"{path.name}: invalid sdist root or pyproject.toml")
    missing = sorted(wanted.keys() - seen)
    require(not missing, f"{path.name}: missing UI assets {missing}")
    return {"files": len(seen), "ui_assets": len(assets), "license": "MIT"}


def _load_forbidden_terms(args):
    terms = list(getattr(args, "forbidden_term", ()) or ())
    for path in getattr(args, "forbidden_terms_file", ()) or ():
        terms.extend(line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
    return [t.casefold() for t in terms if t]


def _scan_exported_tree(tree, terms):
    for item in sorted(tree.rglob("*")):
        rel = item.relative_to(tree).as_posix()
        folded_parts = [part.casefold() for part in item.relative_to(tree).parts]
        require("__pycache__" not in folded_parts and ".env" not in folded_parts and
                not any(part.endswith(".pyc") for part in folded_parts), f"export: unwanted {rel}")
        data = b"" if item.is_symlink() or not item.is_file() else item.read_bytes()
        scan_text = data.decode("utf-8", errors="replace")
        for value in ("/" + rel.casefold(), scan_text.casefold()):
            require(not HOME_PATH.search(value), f"export: machine-local path in {rel}")
            require(not any(term in value for term in terms), f"export: forbidden term in {rel}")
        require(not PRIVATE_KEY.search(rel.encode()) and not PRIVATE_KEY.search(data),
                f"export: private key in {rel}")


def check_artifacts(args):
    repo = args.repo.resolve()
    version = tomllib.loads((repo / "pyproject.toml").read_text())["project"]["version"]
    require((repo / "src/dcp/__init__.py").is_file(), "missing source dcp package")
    runtime = run([sys.executable, "-IB", "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
                   "import dcp; print(dcp.__version__)", str(repo / "src")], repo)
    require(runtime == version, "dcp.__version__ differs from pyproject.toml")
    assets = {p.relative_to(repo / "src"): p for p in (repo / "src" / ASSETS).rglob("*")
              if p.is_file() and "__pycache__" not in p.parts
              and p.name != ".DS_Store" and p.suffix not in (".pyc", ".pyo", ".pyd")}
    require(assets, "no source UI assets to compare")
    terms = _load_forbidden_terms(args)
    return {"version": version, "wheel": inspect_artifact(args.wheel, True, assets, version, terms),
            "sdist": inspect_artifact(args.sdist, False, assets, version, terms)}


def clean_environment(home):
    home.mkdir()
    git = shutil.which("git")
    require(git, "git is required")
    path = os.pathsep.join([str(Path(git).absolute().parent), os.defpath])
    return {"HOME": str(home), "USER": "release-gate", "PATH": path, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
            "TMPDIR": str(home.parent), "PYTHONNOUSERSITE": "1", "LC_ALL": "C",
            "GIT_AUTHOR_NAME": "DCP Maintainers", "GIT_COMMITTER_NAME": "DCP Maintainers",
            "GIT_AUTHOR_EMAIL": "maintainers@dev-control-plane.invalid",
            "GIT_COMMITTER_EMAIL": "maintainers@dev-control-plane.invalid"}


def install_wheel(root, env, python, wheel):
    run([python, "-I", "-m", "venv", "--without-pip", "venv"], root, env)
    bin_dir = root / "venv/bin"
    target = bin_dir / "python"
    env["PATH"] = os.pathsep.join([str(bin_dir), env["PATH"]])
    if uv := shutil.which("uv"):
        run([uv, "--no-config", "--offline", "--no-cache", "pip", "install", "--python", target,
             "--no-deps", "--no-index", wheel], root, env)
    elif ((pip_exe := shutil.which("pip3") or shutil.which("pip")) and
          subprocess.run([pip_exe, "--isolated", "--python", target, "--version"], cwd=root, env=env,
                         capture_output=True, timeout=15).returncode == 0):
        run([pip_exe, "--isolated", "--disable-pip-version-check", "--python", target,
             "install", "--no-index", "--no-deps", wheel], root, env)
    else:
        run([target, "-I", "-m", "ensurepip"], root, env)
        pip = [target, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check"]
        run([*pip, "install", "--no-index", "--no-deps", wheel], root, env)
        run([*pip, "uninstall", "-y", "pip"], root, env)
    return bin_dir


@contextmanager
def server(root, env, cli, fetch):
    db = root / "dcp.sqlite3"
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", 0))
        except OSError as exc:
            raise ValueError(f"cannot bind the loopback port for the onboarding server: {exc}") from exc
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    with (root / "server.log").open("w+") as log:
        proc = subprocess.Popen([cli, "up", "--foreground", "--db", db, "--host", "127.0.0.1",
                                 "--port", str(port)], cwd=root, env=env, stdout=log, stderr=log)
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and proc.poll() is None:
                try:
                    with fetch(url + "/health", timeout=1) as response:
                        info = json.load(response).get("service", {})
                    if info.get("db") == str(db) and info.get("pid") == proc.pid:
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(0.1)
            else:
                log.seek(0)
                raise ValueError(f"server did not become ready: {log.read()}")
            yield db, url
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def onboarding(root, env, cli, fetch, db, url):
    repo = root / "sample-app"
    repo.mkdir()
    def git(cwd, *words):
        return run(["git", *words], cwd, env)

    def dcp(cwd, *words, expected=0):
        return json.loads(run([cli, "--core-url", url, *words], cwd, env, expected))

    git(repo, "init", "-b", "main")
    for key, value in (("user.name", env["GIT_AUTHOR_NAME"]), ("user.email", env["GIT_AUTHOR_EMAIL"])):
        git(repo, "config", key, value)
    (repo / "sample.py").write_text("def answer(): return 42\n")
    (repo / "test_sample.py").write_text("import unittest\nfrom sample import answer\n"
        "class SampleTest(unittest.TestCase):\n    def test_answer(self): self.assertEqual(answer(), 42)\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "Start sample project")
    # init is local-DB-only. All subsequent project commands use the live HTTP service.
    init = json.loads(run([cli, "--db", db, "init", "--project", repo.name,
                           "--verify-cmd", "python -m unittest discover -v"], repo, env))
    require(init["verification"]["status"] == "passed", "initial verification failed")
    doctor = dcp(repo, "doctor")
    require(doctor["ok"], "doctor failed")
    title = "Verify the sample answer"
    task = dcp(repo, "task", "add", "--title", title, "--paths", "sample.py", "--ac", "Answer equals 42")["task"]
    claim = dcp(repo, "task", "claim", "--id", task["task_id"], "--harness", "human",
                "--owner", "release-gate", "--worktree", "--worktree-dir", root / "worktrees",
                "--mirrors-file", init["anchor"]["mirrors_registry"])
    require(claim["claim_bound"], "worktree has no bound claim")
    tree, bare = Path(claim["worktree_path"]), Path(init["repo_path"])
    before = git(bare, "rev-parse", "refs/heads/main")
    checks = {"project": repo.name, "initial_verification": init["verification"]["status"], "doctor": doctor["ok"],
              "task": task["task_id"], "claim_bound": claim["claim_bound"]}
    for stage, expr in (("broken", "0"), ("fixed", "40 + 2")):
        (tree / "sample.py").write_text(f"def answer(): return {expr}\n")
        git(tree, "commit", "-am", stage)
        receipt = dcp(tree, "land", "--wait", "60", expected=int(stage == "broken"))
        op = receipt["operation"]
        verify = op["result"]["decision"]["verification"]
        after = git(bare, "rev-parse", "refs/heads/main")
        if stage == "broken":
            require(op["state"] == "failed" and verify["status"] == "failed" and before == after and
                    any("AssertionError" in step["tail_excerpt"] for step in verify["steps"]),
                    "broken candidate did not fail its test with main unchanged")
        else:
            merge = op["result"]["merge"]
            require(op["state"] == "succeeded" and verify["status"] == "passed" and before != after and
                    (merge["old_base_sha"], merge["new_head_sha"]) == (before, after) and
                    git(bare, "rev-parse", after + "^{tree}") == git(tree, "rev-parse", "HEAD^{tree}"),
                    "fixed candidate failed verified CAS delivery")
            checks["task_state"] = dcp(repo, "task", "show", "--id", task["task_id"])["task"]["state"]
            require(checks["task_state"] == "done", "task did not settle")
        checks[stage] = {"state": op["state"], "verification": verify["status"], "before": before, "after": after}
    for view, query in (("board", ""), ("dag", "?view=tasks&layout=dag")):
        with fetch(url + "/ui/projects/" + repo.name + query, timeout=5) as page:
            html = page.read().decode()
            require(page.status == 200 and repo.name in html and title in html, f"missing project/task in {view}")
            checks[view] = page.status
    return checks


def blackbox_smoke(args):
    python = shutil.which(str(args.python))
    require(python, f"python interpreter not found: {args.python}")
    with tempfile.TemporaryDirectory(prefix="dcp-release-") as tmp:
        root = Path(tmp).resolve()
        env = clean_environment(root / "home")
        bin_dir = install_wheel(root, env, os.path.abspath(python), args.wheel.resolve())
        cli = bin_dir / "dcp"
        probe = ("import json, dcp; from importlib.metadata import version; "
                 "from dcp.plugins import default_registry; "
                 "print(json.dumps([dcp.__version__, version('dev-control-plane'), default_registry().list_names()]))")
        runtime, metadata, names = json.loads(run([bin_dir / "python", "-I", "-c", probe], root, env))
        require(runtime == metadata, "installed version differs from wheel metadata")
        require(names == ["generic.v1"], f"unexpected adapters {names}")
        demo = json.loads(run([cli, "demo", "--dir", root / "demo", "--json"], root, env))
        bad, fix = demo["broken"], demo["fixed"]
        require(bad["state"] == "failed" and bad["main_before"] == bad["main_after"] and
                fix["state"] == "succeeded" and fix["main_before"] != fix["main_after"] and
                fix["merge"]["new_head_sha"] == fix["main_after"] and fix["merge"]["old_base_sha"] == fix["main_before"]
                and demo["tasks_after"] == {"T-1": "done", "T-2": "ready"}, "unexpected demo outcome")
        fetch = build_opener(ProxyHandler({})).open
        with server(root, env, cli, fetch) as (db, url):
            return {"version": runtime, "adapters": names, "demo": {"broken": bad["state"], "fixed": fix["state"],
                    "tasks": demo["tasks_after"]}, "onboarding": onboarding(root, env, cli, fetch, db, url)}


def export_clean_history(args):
    repo = args.repo.resolve()
    require(not args.output.is_symlink(), "output must not be a symlink")
    output = args.output.resolve()
    require(not repo.is_relative_to(output) and ".git" not in output.parts, "output overlaps source or Git metadata")
    require(not output.exists() or (output.is_dir() and (args.force or not any(output.iterdir()))),
            "output must be an empty directory (use --force to replace it)")
    # Validate Git boundaries in a system temp dir before touching output.parent.
    with tempfile.TemporaryDirectory(prefix="dcp-export-probe-") as probe_tmp:
        probe_env = clean_environment(Path(probe_tmp) / "home")
        source = Path(run(["git", "rev-parse", "--show-toplevel"], repo, probe_env)).resolve()
        common = Path(run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], repo, probe_env)).resolve()
        require(not source.is_relative_to(output) and not output.is_relative_to(common) and
                not common.is_relative_to(output), "output overlaps source or Git metadata")
        if output.is_relative_to(source):
            require(not run(["git", "ls-files", "--", str(output)], source, probe_env), "output contains source files")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp)
        env = clean_environment(stage / "home")
        env.update(GIT_AUTHOR_NAME=args.author_name, GIT_COMMITTER_NAME=args.author_name,
                   GIT_AUTHOR_EMAIL=args.author_email, GIT_COMMITTER_EMAIL=args.author_email)
        def git(cwd, *words):
            return run(["git", *words], cwd, env)
        archive = stage / "head.tar"
        git(source, "archive", "--format=tar", "-o", archive, "HEAD")
        tree = stage / "release"
        tree.mkdir()
        with tarfile.open(archive) as files:
            files.extractall(tree, filter="data")
        for raw_rel in getattr(args, "exclude_path", ()) or ():
            rel = PurePosixPath(str(raw_rel).replace("\\", "/"))
            require(rel.parts and not rel.is_absolute() and ".." not in rel.parts,
                    f"invalid exclude path: {raw_rel}")
            target = tree.joinpath(*rel.parts)
            if target.is_symlink() or target.is_file():
                target.unlink()
            elif target.is_dir():
                shutil.rmtree(target)
        _scan_exported_tree(tree, _load_forbidden_terms(args))
        git(tree, "init", "--template=", "-b", "main")
        git(tree, "add", "--force", ".")
        git(tree, "commit", "--allow-empty", "-m", args.message)
        if args.tag:
            git(tree, "tag", "--", args.tag)
        count = int(git(tree, "rev-list", "--count", "HEAD"))
        require(count == 1, "export must have one root commit")
        summary = {"commit_sha": git(tree, "rev-parse", "HEAD"), "commit_count": count,
                   "file_count": git(tree, "ls-files", "-z").count("\0"), "tag": args.tag}
        previous = stage / "previous"
        if output.exists():
            if args.force:
                output.rename(previous)
            else:
                output.rmdir()
        try:
            tree.rename(output)
        except OSError:
            if previous.exists():
                previous.rename(output)
            raise
        return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(required=True)
    check = sub.add_parser("check-artifacts", help="inspect wheel and sdist before publication")
    check.set_defaults(action=check_artifacts)
    check.add_argument("--repo", required=True, type=Path)
    check.add_argument("--sdist", required=True, type=Path)
    check.add_argument("--forbidden-term", action="append", default=[], help="additional case-insensitive substring")
    check.add_argument("--forbidden-terms-file", type=Path, action="append", default=[], help="one substring per line")
    smoke = sub.add_parser("blackbox-smoke", help="exercise installed-wheel delivery and the local web UI")
    smoke.set_defaults(action=blackbox_smoke)
    smoke.add_argument("--python", default=sys.executable)
    for cmd in (check, smoke):
        cmd.add_argument("--wheel", required=True, type=Path)
    export = sub.add_parser("export-clean-history", help="export the HEAD snapshot as a new single-commit repository")
    export.set_defaults(action=export_clean_history)
    export.add_argument("--repo", required=True, type=Path)
    export.add_argument("--output", required=True, type=Path)
    export.add_argument("--force", action="store_true", help="replace an existing output directory")
    export.add_argument("--tag")
    export.add_argument("--message", default="Initial public release")
    export.add_argument("--author-name", default="DCP Maintainers")
    export.add_argument("--author-email", default="maintainers@dev-control-plane.invalid")
    export.add_argument("--exclude-path", action="append", default=[], help="repo-relative path to omit from public snapshot")
    export.add_argument("--forbidden-term", action="append", default=[], help="additional case-insensitive substring to reject")
    export.add_argument("--forbidden-terms-file", type=Path, action="append", default=[], help="one forbidden substring per line")
    args = parser.parse_args()
    try:
        print(json.dumps(args.action(args), indent=2))
    except (KeyError, OSError, ValueError, subprocess.SubprocessError, tarfile.TarError, zipfile.BadZipFile) as exc:
        parser.exit(1, f"release gate failed: {exc}\n")


if __name__ == "__main__":
    main()
