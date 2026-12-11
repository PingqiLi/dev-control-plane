"""A self-contained, inspectable Git and unittest walkthrough."""
from argparse import Namespace
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
import uuid

from ..core import StateDB, ValidationError
from ..core.service_presence import live_service
from ..server import ControlPlaneApp
from ..server.proxy_access import is_loopback_host
from .client import _default_db_path, _HttpClient, _LocalAppClient
from .hints import connection_flags
from .onboarding import git, initialize
from .quickstart import child_env, probe, service_url, up


_MODULE = "def multiply(a, b):\n    return a + b\n"
_TEST = """import unittest
from arithmetic import multiply


class MultiplicationTest(unittest.TestCase):
    def test_multiply(self):
        self.assertEqual(multiply(2, 3), 6)
"""


def _cli(cwd, flags, words, *, expected=0):
    argv = [sys.executable, "-m", "dcp", *flags, *words]
    proc = subprocess.run(argv, cwd=cwd, env=child_env(), capture_output=True, text=True, timeout=100)
    if proc.returncode != expected:
        raise ValidationError(f"{shlex.join(words)} exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()}")
    return json.loads(proc.stderr if expected else proc.stdout)


def _running_demo_client(service_db):
    def eligible(info):
        workers = info.get("workers")
        return (info.get("db") == str(service_db) and isinstance(workers, int) and workers > 0
                and not info.get("requires_auth"))

    info = live_service(service_db)
    url = service_url(info)
    if url and eligible(info) and is_loopback_host(urlsplit(url).hostname):
        health = probe(url)
        if health and eligible(health.get("service", {})):
            return _HttpClient(url)
    return None


def walkthrough(args, remote, emit):
    if remote and not is_loopback_host(urlsplit(remote.base_url).hostname or ""):
        raise ValidationError("the demo requires a Core on this host with access to the demo Git repository")
    folder = args.dir.expanduser().resolve() if args.dir else Path(tempfile.mkdtemp(prefix="dcp-demo-")).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    if any(folder.iterdir()):
        raise ValidationError(f"demo needs an empty directory: {folder}")
    db = folder / "state.sqlite3"
    if remote is None:
        remote = _running_demo_client((args.db or _default_db_path()).expanduser().resolve())
    started = {}
    if args.serve and not remote:
        up(Namespace(db=db, host="127.0.0.1", port=None, workers=4, foreground=False, json=True), started.update)
        remote = _HttpClient(started["listen_url"])
    if remote:
        client = remote
        flags = connection_flags(config=args.config, core_url=None if args.config else remote.base_url,
                                 token_env=getattr(remote, "token_env", None))
    else:
        client = _LocalAppClient(ControlPlaneApp(StateDB(db)))
        flags = ["--db", str(db)]
    pid = "demo-" + uuid.uuid4().hex[:8] if remote or args.db else "demo"
    root = folder / "checkout"
    git(folder, "init", "-b", "main", str(root))
    git(root, "config", "user.name", "DCP Demo")
    git(root, "config", "user.email", "demo@localhost")
    git(root, "config", "commit.gpgsign", "false")
    (root / "arithmetic").mkdir()
    (root / "arithmetic/__init__.py").write_text(_MODULE)
    (root / "tests").mkdir()
    (root / "tests/__init__.py").touch()
    (root / "tests/test_identity.py").write_text(
        "import unittest\nfrom arithmetic import multiply\n\n"
        "class Identity(unittest.TestCase):\n    def test_two_by_two(self):\n        self.assertEqual(multiply(2, 2), 4)\n")
    git(root, "add", ".")
    git(root, "commit", "-m", "Start a tiny arithmetic package")
    registration = {}
    mirrors = folder / "local_mirrors.json"
    init_args = Namespace(mirrors_file=mirrors, db=None if remote else db, project=pid, no_verify=True,
                          verify_cmd=[shlex.join([sys.executable, "-m", "unittest", "discover", "-v"])])
    initialize(init_args, client, registration.update, root=root, state=folder)
    tasks = f"/v1/projects/{pid}/tasks"
    first = client.request("POST", tasks, {"task_id": "T-1", "title": "Fix multiplication for unequal operands",
                           "owned_paths": ["arithmetic/", "tests/"], "acceptance": ["Two times three equals six"]})
    second = client.request("POST", tasks, {"task_id": "T-2", "title": "Document the multiplication example",
                            "owned_paths": ["README.md"], "depends_on": ["T-1"],
                            "acceptance": ["README shows the tested result"]})
    bare = Path(registration["repo_path"])
    worktrees = folder / "worktrees"
    claim = ["task", "claim", "--project", pid, "--id", "T-1", "--harness", "human", "--worktree",
             "--worktree-dir", str(worktrees), "--mirrors-file", str(mirrors)]
    land = ["land", "--project", pid, "--wait", "60"]
    (folder / "test_multiply.py").write_text(_TEST)
    (folder / "fixed.py").write_text(_MODULE.replace("a + b", "a * b"))
    before = {"T-1": first["task"]["state"], "T-2": second["task"]["state"]}
    result = {"demo_dir": str(folder), "checkout": str(root), "canonical_repo": str(bare),
              "project_id": pid, "db": started.get("db") if remote else str(db), "tasks_before": before,
              "cleanup_hint": shlex.join(["rm", "-rf", "--", str(folder)]),
              "ui_url": f"{remote.base_url}/ui/projects/{pid}" if remote else None}
    if remote and not started and not args.db:
        # Keep the shared board free of active projects pointing to a removed repo.
        pause = shlex.join(["dcp", *flags, "project", "pause", pid])
        result["cleanup_hint"] = f"{pause} && " + result["cleanup_hint"]
    if started.get("status") == "started":
        result["cleanup_hint"] = f"kill {started['pid']} && " + result["cleanup_hint"]
    if args.setup_only:
        worktree = worktrees / f"{pid}-t-1"
        result["next_commands"] = [shlex.join(words) for words in (
            ["cd", str(root)], ["dcp", *flags, *claim], ["cd", str(worktree)],
            ["cp", str(folder / "test_multiply.py"), "tests/"], ["git", "add", "tests/test_multiply.py"],
            ["git", "commit", "-m", "Reproduce incorrect multiplication"], ["dcp", *flags, *land],
            ["cp", str(folder / "fixed.py"), "arithmetic/__init__.py"], ["git", "commit", "-am", "Fix multiplication"],
            ["dcp", *flags, *land], ["dcp", *flags, "status", "--project", pid])]
    else:
        if not args.json:
            print("Claim T-1 and create its worktree. T-2 waits for this fix.", flush=True)
        claimed = _cli(root, flags, claim)
        result["claim"] = {"task_id": claimed["task"]["task_id"], "state": claimed["task"]["state"],
                           "claim_bound": claimed["claim_bound"], "branch": claimed["branch"]}
        worktree = Path(claimed["worktree_path"])
        result["worktree"] = str(worktree)
        if not args.json:
            print(f"Claimed T-1 in {worktree}", flush=True)
        old = git(bare, "rev-parse", "refs/heads/main")
        for broken in (True, False):
            if not args.json:
                print("Commit the failing regression test and run dcp land --wait." if broken else
                      "Fix multiply(), commit the change and run dcp land --wait again.", flush=True)
            source = folder / ("test_multiply.py" if broken else "fixed.py")
            path = worktree / ("tests/test_multiply.py" if broken else "arithmetic/__init__.py")
            path.write_bytes(source.read_bytes())
            git(worktree, "add", "--", str(path))
            git(worktree, "commit", "-m",
                "Reproduce incorrect multiplication" if broken else "Fix multiplication")
            receipt = _cli(worktree, flags, land, expected=1 if broken else 0)
            op = receipt.get("operation", {})
            verification = (op.get("result") or {}).get("decision", {}).get("verification") or {}
            steps = verification.get("steps", [])
            current = git(bare, "rev-parse", "refs/heads/main")
            attempt = {"operation_id": op.get("operation_id"), "state": op.get("state"),
                       "candidate": git(worktree, "rev-parse", "HEAD"), "main_before": old, "main_after": current,
                       "verification": verification}
            if broken:
                if (op.get("state") != "failed" or current != old or not any(
                        "AssertionError" in step["tail_excerpt"] for step in steps)):
                    raise ValidationError(f"expected a failed regression test with unchanged main: {receipt}")
            else:
                merge = (op.get("result") or {}).get("merge") or {}
                if (op.get("state") != "succeeded" or verification.get("status") != "passed" or current == old
                        or merge.get("new_head_sha") != current or merge.get("old_base_sha") != old):
                    raise ValidationError(f"expected a verified merge: {receipt}")
                attempt["merge"] = merge
            result["broken" if broken else "fixed"] = attempt
            if not args.json:
                print(f"{attempt['operation_id']} {op['state']}\n{steps[0]['tail_excerpt']}\nmain: {old} -> {current}", flush=True)
        after = {tid: client.request("GET", f"{tasks}/{tid}")["task"]["state"] for tid in before}
        if before != {"T-1": "ready", "T-2": "pending"} or after != {"T-1": "done", "T-2": "ready"}:
            raise ValidationError(f"unexpected task transitions: {before} -> {after}")
        result["tasks_after"] = after
        if not args.json:
            print("T-1 is done. T-2 is now ready.")
    if args.json:
        return emit(result)
    print(f"Demo directory: {folder}")
    if result["ui_url"]:
        print("TaskBoard:", result["ui_url"])
    if args.setup_only:
        print("\n".join(result["next_commands"]))
    print("Cleanup:", result["cleanup_hint"])
    return 0
