"""Rehearse parallel task delivery over loopback using a disposable Git remote."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import threading
import time

import dcp
from dcp.core import StateDB, TaskSpec
from dcp.server import ControlPlaneApp, WorkerPool
from dcp.server.http import create_http_server
from dcp.core.projects import ProjectSpec


def require(value, reason):
    if not value:
        raise RuntimeError(reason)


def git(repo, *args, check=True):
    r = subprocess.run(
        ["git", "-C", str(repo), *args],
        text=True,
        capture_output=True,
        timeout=20,
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_EDITOR": "true",
        },
    )
    if check:
        require(r.returncode == 0, f"git {args[0]} failed: {r.stderr[:240]}")
    return r.stdout.strip() if check else r.returncode


class Rehearsal:
    def __init__(self, root):
        self.root, self.repo, self.mirror = root, root / "remote.git", root / "main"
        self.db = StateDB(root / "state.db")
        self.app = ControlPlaneApp(self.db)
        self.calls = Counter()
        git(root, "init", "--bare", "-b", "main", str(self.repo))
        git(root, "clone", str(self.repo), str(self.mirror))
        git(self.mirror, "config", "user.name", "Integration")
        git(self.mirror, "config", "user.email", "integration@example.org")
        (self.mirror / ".dcp.toml").write_text('project = "demo"\n')
        (self.mirror / "registry.py").write_text("formats = ['core']\n")
        (self.mirror / "caller.py").write_text("from registry import formats\n")
        (self.mirror / "one.txt").write_text("0")
        (self.mirror / "two.txt").write_text("0")
        git(self.mirror, "add", ".")
        git(self.mirror, "commit", "-m", "seed")
        git(self.mirror, "push", "-u", "origin", "main")
        spec = ProjectSpec(
            "demo",
            "local",
            "localhost",
            "demo",
            "example/demo",
            "main",
            "generic.v1",
            {
                "tasks": {"path_mode": "adaptive", "shared_non_exclusive_paths": ["registry.py"]},
                "merge": {"target_branch": "main", "strategy": "squash", "local_only": True},
                "verify": {
                    "repo_path": str(self.repo),
                    "executor": "local_sandbox",
                    "commands": [
                        {
                            "name": "integration",
                            "cmd": [
                                "python3",
                                "-c",
                                "from pathlib import Path; import caller; assert 'core' in caller.formats; "
                                "assert (Path('one.txt').read_text(),Path('two.txt').read_text()) != ('1','1')",
                            ],
                        }
                    ],
                },
            },
        )
        self.app.projects.register(spec)
        self.server = create_http_server(self.app, port=0)
        self.url = "http://127.0.0.1:" + str(self.server.server_port)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        self.app.shadow_reviews.stop()
        self.app.workspaces.drain_warm_pool()
        self.db.close()

    def cli(self, repo, *args):
        self.calls[" ".join(args[:2]) if args[0] == "task" else args[0]] += 1
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("DCP_", "GIT_", "CODEX_", "ANTIGRAVITY_"))
        }
        env.update(
            HOME=str(self.root),
            PYTHONPATH=str(Path(dcp.__file__).resolve().parents[1]),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
        )
        p = subprocess.run(
            [sys.executable, "-m", "dcp", "--core-url", self.url, *args],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        require(p.returncode == 0, f"local {args[0]} failed ({p.returncode})")
        return json.loads(p.stdout)

    def claim(self, tid, *paths):
        work = self.root / tid
        git(self.mirror, "fetch", "origin", "main")
        git(self.mirror, "worktree", "add", "-b", tid, str(work), "origin/main")
        self.app.tasks.add_task("demo", TaskSpec(tid, tid, owned_paths=tuple(paths)))
        r = self.cli(
            work,
            "task",
            "claim",
            "--id",
            tid,
            "--owner",
            tid,
            "--harness",
            "human",
            "--worktree",
            str(work),
        )
        require(r["claim_bound"], "worktree was not bound")
        ctx = self.cli(work, "task", "context", "--id", tid)["context"]
        require(
            ctx["paths"] == list(paths) and "active_other_leases" not in ctx, "unexpected path context"
        )
        return work

    def commit(self, work, files):
        for name, text in files.items():
            p = work / name
            p.parent.mkdir(exist_ok=True, parents=True)
            p.write_text(text)
        git(work, "add", ".")
        git(work, "commit", "-m", work.name)

    def submit(self, work):
        head = git(work, "rev-parse", "HEAD")
        git(work, "push", "origin", f"HEAD:refs/staging/{work.name}-{head[:12]}")
        result = self.cli(work, "land", "--task", work.name, "--commit", head, "--no-wait")
        return result["operation"]["operation_id"]

    def run(self, oid):
        require(
            WorkerPool(self.app).run_once(project_id="demo", operation_id=oid, run_maintenance=False),
            "operation not runnable",
        )
        return self.app.ops.get("demo", oid)

    def counts(self):
        with self.db.read() as conn:
            return {
                k: conn.execute("SELECT count(*) FROM " + k).fetchone()[0]
                for k in ("verification_runs", "merge_intents", "task_messages")
            }

    def tip(self):
        return git(self.repo, "rev-parse", "main")


def cycle(demo):
    """The two requests converge without dropping either author's hunk."""
    seed = demo.claim("SETUP")
    original = "top=0\n" + "# middle\n" * 16 + "bottom=0\n"
    targets = ["lib/first.py", "lib/second.py"]
    demo.commit(seed, {x: original for x in targets})
    require(demo.run(demo.submit(seed)).state == "succeeded", "missing cycle fixture")
    writers = [demo.claim(tid, path) for tid, path in zip(("OWNER1", "OWNER2"), targets)]
    for work, part in zip(writers, ("top", "bottom")):
        demo.commit(work, {x: original.replace(part + "=0", part + "=1") for x in targets})
    old = demo.tip()
    requests = [demo.submit(work) for work in writers]
    before = demo.counts()
    for oid in requests:
        require(demo.run(oid).state == "queued", "expected suspended operation")
    require(
        demo.tip() == old and before["verification_runs"] == demo.counts()["verification_runs"],
        "a waiter consumed CI or changed the branch",
    )
    # Open a new server and pool on the same store to exclude memory-only wakeups.
    reopened = StateDB(demo.db.path)
    app = ControlPlaneApp(reopened)
    try:
        for _ in requests:
            require(
                WorkerPool(app).run_once(project_id="demo", run_maintenance=False), "unresolved cycle"
            )
        for oid in requests:
            op = app.ops.get("demo", oid)
            require(op.state == "succeeded" and op.attempts == 2, "waiter didn't resume exactly once")
        require(not WorkerPool(app).run_once(run_maintenance=False), "duplicate delivery")
    finally:
        app.workspaces.drain_warm_pool()
        reopened.close()
    for path in targets:
        text = git(demo.repo, "show", "main:" + path)
        require("top=1" in text and "bottom=1" in text, "lost a hunk")
    require(demo.counts()["merge_intents"] == before["merge_intents"] + 2, "duplicate settlement")
    return {"authors": 2, "checks_while_waiting": 0, "resumed": 2, "preserved_changes": 4}


def collision(demo):
    """Two previously unplanned additions race. Retry with a refreshed candidate."""
    a, b = demo.claim("ADD1"), demo.claim("ADD2")
    path = "lib/new_module.py"
    demo.commit(a, {path: "a=1\n"})
    demo.commit(b, {path: "b=1\n"})
    first, second = demo.submit(a), demo.submit(b)
    require(demo.run(first).state == "succeeded", "add/add first candidate failed")
    tip = demo.tip()
    before = demo.counts()
    rejected = demo.run(second)
    require(
        rejected.state == "failed" and rejected.result.get("conflict_paths") == [path], "add/add missed"
    )
    require(
        demo.tip() == tip and before["verification_runs"] == demo.counts()["verification_runs"],
        "add/add ran CI or advanced main",
    )
    git(b, "fetch", "origin", "main")
    require(git(b, "rebase", "origin/main", check=False) != 0, "missing add/add conflict")
    (b / path).write_text("a=1\nb=1\n")
    git(b, "add", path)
    git(b, "rebase", "--continue")
    require(demo.run(demo.submit(b)).state == "succeeded", "add/add retry failed")
    require(git(demo.repo, "show", "main:" + path) == "a=1\nb=1", "lost add/add changes")
    return True


def rollback(demo):
    prior = demo.app.projects.get("demo").spec
    strict = replace(prior, config={**prior.config, "tasks": {"path_mode": "strict"}})
    demo.app.projects.update_config(strict)
    author = demo.claim("STRICT")
    demo.commit(author, {"strict.txt": "cannot implicitly expand"})
    head = git(author, "rev-parse", "HEAD")
    git(author, "push", "origin", "HEAD:refs/staging/strict")
    tip = demo.tip()
    r = demo.app.dispatch(
        "POST",
        "/v1/projects/demo/land",
        raw_body=json.dumps(
            {
                "task_id": "STRICT",
                "claim_token": demo.app.tasks.get("demo", "STRICT").claim_token,
                "commit_sha": head,
            }
        ).encode(),
    )
    require(
        r.status == 409 and demo.tip() == tip and "strict.txt" in r.body["message"],
        "strict fallback changed main",
    )
    demo.app.projects.update_config(prior)
    require(demo.run(demo.submit(author)).state == "succeeded", "could not restore adaptive mode")
    return True


def exercise():
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="dcp-delivery-") as folder:
        demo = Rehearsal(Path(folder))
        try:
            a, b = demo.claim("CSV", "registry.py"), demo.claim("PDF", "registry.py")
            demo.commit(a, {"registry.py": "formats = ['core', 'csv']\n"})
            demo.commit(b, {"registry.py": "formats = ['core', 'pdf']\n"})
            first, second = demo.submit(a), demo.submit(b)
            require(demo.run(first).state == "succeeded", "first author failed")
            tip = demo.tip()
            before = demo.counts()
            conflict = demo.run(second)
            require(
                conflict.state == "failed" and conflict.result["error_code"] == "merge_conflict",
                "missing conflict",
            )
            unnecessary_checks = demo.counts()["verification_runs"] - before["verification_runs"]
            require(
                demo.tip() == tip and unnecessary_checks == 0, "conflict advanced main or started CI"
            )
            recovery = conflict.result.get("recovery") or {}
            require(
                recovery.get("kind") == "resolve_merge_conflict"
                and recovery["conflict_paths"] == ["registry.py"]
                and recovery["base_sha"] == tip,
                "missing recovery context",
            )
            with demo.db.read() as conn:
                notices = conn.execute(
                    "SELECT target_task_id,target_owner_gen FROM task_messages "
                    "WHERE from_principal='dcp:merge-conflict'"
                ).fetchall()
            require(
                [tuple(r) for r in notices] == [("PDF", recovery["owner_gen"])],
                "wrong conflict recipient",
            )
            held = demo.app.tasks.get("demo", "PDF")
            require(held.state == "claimed", "conflict lost owner")
            git(b, "fetch", "origin", "main")
            require(git(b, "rebase", "origin/main", check=False) != 0, "expected content conflict")
            require(
                git(b, "diff", "--name-only", "--diff-filter=U") == "registry.py", "unexpected paths"
            )
            (b / "registry.py").write_text("formats = ['core', 'csv', 'pdf']\n")
            git(b, "add", "registry.py")
            git(b, "rebase", "--continue")
            require(demo.app.tasks.get("demo", "PDF").claim_token == held.claim_token, "claim replaced")
            fixed = demo.run(demo.submit(b))
            require(
                fixed.state == "succeeded" and demo.app.tasks.get("demo", "PDF").state == "done",
                "resolution failed",
            )
            require(
                git(demo.repo, "show", "main:registry.py") == "formats = ['core', 'csv', 'pdf']",
                "lost format",
            )
            empty = demo.claim("NEW")
            files = {f"src/mod{i}.py": f"n = {i}\n" for i in range(10)}
            files.update(
                {
                    "tests/test_extra.py": "def test_ok(): assert True\n",
                    "caller.py": "from registry import formats\ncount = len(formats)\n",
                }
            )
            demo.commit(empty, files)
            pending = demo.submit(empty)
            observed = demo.app.tasks.path_observations("demo", "NEW")
            require(set(observed["paths"]) == set(files), "CLI did not register the committed changes")
            expanded = demo.run(pending)
            require(expanded.state == "succeeded", "unexpected expansion denial")
            require(not demo.app.tasks.get("demo", "NEW").owned_paths, "plan mutated")
            for p, text in files.items():
                require(git(demo.repo, "show", "main:" + p) == text.strip(), "incomplete expansion")
            cycle_result = cycle(demo)
            add_collision = collision(demo)
            restored = rollback(demo)
            left, right = demo.claim("LEFT", "one.txt"), demo.claim("RIGHT", "two.txt")
            demo.commit(left, {"one.txt": "1"})
            demo.commit(right, {"two.txt": "1"})
            one, two = demo.submit(left), demo.submit(right)
            require(demo.run(one).state == "succeeded", "valid independent change failed")
            tip = demo.tip()
            bad = demo.run(two)
            require(
                bad.state == "failed"
                and bad.result.get("error_code") == "integration_check_failed"
                and tip == demo.tip(),
                "incompatible result advanced main",
            )
            extra = sum(
                count
                for action, count in demo.calls.items()
                if action not in {"task claim", "task context", "land"}
            )
            require(extra == 0, "extra author step")
            require(demo.counts()["task_messages"] == 2, "unexpected notification count")
            return dict(
                status="passed",
                elapsed_seconds=round(time.monotonic() - start, 3),
                commands=dict(demo.calls),
                conflict_ci_runs=unnecessary_checks,
                merged_formats=["core", "csv", "pdf"],
                expansion_files=len(files),
                author_path_commands=extra,
                spec_acknowledgements=demo.calls["task ack"],
                guarded_combination=True,
                totals=demo.counts(),
                cycle=cycle_result,
                add_collision=add_collision,
                strict_rollback=restored,
            )
        finally:
            demo.close()


if __name__ == "__main__":
    print(json.dumps(exercise(), indent=2))
