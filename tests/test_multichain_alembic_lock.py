"""Independent migration graphs and their delivery queue locks."""

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest

from dcp.core import ProjectSpec, StateDB
from dcp.core.contracts import ReviewVerdict
from dcp.plugins.alembic_migration import AlembicMergePolicy, inspect_alembic_chain_in_git
from dcp.plugins.generic import DeclarativeMergePolicy
from dcp.plugins.protocol import resolve_merge_lock_key
from dcp.server import ControlPlaneApp, worker
from dcp.server.worker import WorkerPool
from test_worker_pool import _init_bare_with_work, _push_feature


DATA = "alembic/versions_data"
RESEARCH = "alembic/versions_research"
TRADING = "alembic/versions_trading"
BASELINE = "alembic/versions"
LOCK = "migration-chain:main"


def revision(name, parent=None):
    return f"revision = {name!r}\ndown_revision = {parent!r}\n"


@pytest.fixture
def chains(tmp_path):
    bare, work, initial = _init_bare_with_work(tmp_path)
    files = {f"{BASELINE}/foo.py": revision("legacy")}
    for prefix, head in [(DATA, "d1"), (RESEARCH, "r1"), (TRADING, "t1")]:
        # A common revision ID is legal across independent graphs.
        files[f"{prefix}/root.py"] = revision("root")
        files[f"{prefix}/head.py"] = revision(head, "root")
    base = _push_feature(work, initial, "main", files, "seed independent graphs")
    spec = ProjectSpec(
        project_id="demo", provider="local", host="localhost", repository_id="demo",
        repository_slug="org/demo", default_branch="main", adapter="generic.v1",
        config={
            "merge": {"frozen_migration_prefixes": [BASELINE]},
            "verify": {"repo_path": str(bare), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}],
                       "migration_prefixes": [DATA + "/", RESEARCH, TRADING]},
        },
    )
    return spec, work, base


def plan(spec, head, paths, *, skip_ci=True):
    return AlembicMergePolicy().plan_merge(
        spec, aggregate_key="task", head_sha=head, changed_files=tuple(paths), verification=None,
        review=ReviewVerdict(status="approved", reason="reviewed"), skip_ci_authorized=skip_ci,
    )


@pytest.mark.parametrize("prefixes", [(DATA,), (DATA, RESEARCH)])
def test_linear_chains(chains, prefixes):
    spec, work, base = chains
    changes = {f"{p}/head.py": revision("d1" if p == DATA else "r1", "root") + "# edited\n" for p in prefixes}
    head = _push_feature(work, base, "candidate", changes, "edit migrations")
    result = plan(spec, head, changes)
    assert result.allowed and result.reason == "migration_fifo_ready"
    assert result.queue_lock_key == (f"{LOCK}:{DATA}" if len(prefixes) == 1 else LOCK)


@pytest.mark.parametrize("prefix,parent,heads,broken", [(DATA, "root", 2, 0), (RESEARCH, "d1", 2, 1)])
def test_conflicting_chain(chains, prefix, parent, heads, broken):
    spec, work, base = chains
    changes = {f"{prefix}/fork.py": revision("fork", parent)}
    if prefix == RESEARCH:
        changes[f"{DATA}/next.py"] = revision("d2", "d1")
    head = _push_feature(work, base, "candidate", changes, "introduce conflict")
    result = plan(spec, head, changes)
    assert not result.allowed and result.requires_rechain
    assert result.reason == f"alembic_chain_conflict:{prefix}:heads={heads},broken={broken}"
    assert result.queue_lock_key == (LOCK if len(changes) > 1 else f"{LOCK}:{prefix}")


def test_frozen_baseline_and_legacy_config(chains):
    spec, work, base = chains
    changes = {f"{BASELINE}/foo.py": revision("legacy") + "# edited\n"}
    head = _push_feature(work, base, "candidate", changes, "edit baseline")
    result = plan(spec, head, changes, skip_ci=False)
    assert not result.allowed and not result.requires_rechain
    assert result.reason == f"frozen_migration_prefix_modified:{BASELINE}"
    assert result.queue_lock_key == LOCK

    legacy = replace(spec, config={**spec.config, "merge": {"migration_prefixes": [BASELINE + "/"]}})
    result = plan(legacy, head, changes)
    assert result.allowed and result.queue_lock_key == LOCK


@pytest.mark.parametrize("endpoint", ["deliver", "land"])
def test_domain_operations_claim_independently(chains, tmp_path, endpoint):
    spec, work, base = chains
    app = ControlPlaneApp(StateDB(tmp_path / "locks.sqlite3"))
    app.projects.register(spec)
    for branch, prefix, parent in [("one", DATA, "d1"), ("two", RESEARCH, "r1"), ("three", DATA, "d1")]:
        changes = {f"{prefix}/{branch}.py": revision(branch, parent)}
        head = _push_feature(work, base, branch, changes, branch)
        response = app.dispatch(
            "POST", f"/v1/projects/demo/{endpoint}",
            raw_body=json.dumps({"aggregate_key": branch, "commit_sha": head, "expected_base_sha": base}).encode(),
        )
        assert response.status == 202, response.body
        assert response.body["lock_key"] == response.body["merge_lock_key"] == f"{LOCK}:{prefix}"
    first = app.ops.claim_next(worker_id="w1")
    second = app.ops.claim_next(worker_id="w2")
    assert {first.lock_key, second.lock_key} == {f"{LOCK}:{DATA}", f"{LOCK}:{RESEARCH}"}
    assert app.ops.claim_next(worker_id="w3") is None


def test_generic_lock_scope():
    policy = DeclarativeMergePolicy()
    base_spec = ProjectSpec(
        project_id="demo",
        provider="local",
        host="localhost",
        repository_id="demo",
        repository_slug="org/demo",
        default_branch="main",
        adapter="generic.v1",
        config={"merge": {"migration_prefixes": [DATA + "/", RESEARCH], "frozen_migration_prefixes": [BASELINE]}},
    )
    assert resolve_merge_lock_key(policy, base_spec, target_branch="main", changed_files=[f"{BASELINE}/foo.py"]) == (
        True,
        LOCK,
    )
    assert resolve_merge_lock_key(
        policy, base_spec, target_branch="main", changed_files=[f"{DATA}/a", f"{RESEARCH}/b"]
    ) == (True, LOCK)
    assert resolve_merge_lock_key(policy, base_spec, target_branch="main", changed_files=[f"{DATA}_old/a"]) == (
        False,
        "branch:main",
    )
    legacy_spec = replace(base_spec, config={"merge": {"migration_prefixes": [BASELINE, BASELINE + "/"]}})
    assert resolve_merge_lock_key(policy, legacy_spec, target_branch="main", changed_files=[f"{BASELINE}/foo.py"]) == (
        True,
        LOCK,
    )


def delivery_app(spec, tmp_path):
    config = {
        **spec.config,
        "review": {"mode": "optional"},
        "merge": {**spec.config["merge"], "allow_authorized_skip_ci": True},
    }
    app = ControlPlaneApp(StateDB(tmp_path / "delivery.sqlite3"))
    app.projects.register(replace(spec, adapter="generic.v1", config=config))
    return app


def post(app, endpoint, **body):
    return app.dispatch("POST", f"/v1/projects/demo/{endpoint}", raw_body=json.dumps(body).encode())


def assert_owner_action(decision, reason):
    assert decision["status"] == "owner_action"
    assert decision["actionable"] is True
    assert decision["merge"]["reason"] == reason
    assert decision["merge"]["allowed"] is False
    assert decision["merge"]["requires_rechain"] is False
    assert decision["merge"]["owner_action_required"] is True


def test_concurrent_squashes_preserve_single_data_head(chains, tmp_path, monkeypatch):
    spec, work, base = chains
    app = delivery_app(spec, tmp_path)
    branches = {
        "single": {f"{DATA}/single.py": revision("single", "d1")},
        "cross": {
            f"{DATA}/cross.py": revision("cross", "d1"),
            f"{RESEARCH}/cross.py": revision("r2", "r1"),
        },
    }
    operation_ids = {}
    for branch, files in branches.items():
        head = _push_feature(work, base, branch, files, branch)
        response = post(app, "land", aggregate_key=branch, commit_sha=head, skip_ci_reason="tested locally")
        assert response.status == 202, response.body
        operation_ids[branch] = response.body["operation"]["operation_id"]

    # Both source heads pass policy on the original base before either worker can merge.
    ready = Barrier(2)
    evaluate = worker.evaluate_gate

    def rendezvous(*args, **kwargs):
        decision = evaluate(*args, **kwargs)
        assert decision.status == "ready"
        ready.wait(timeout=10)
        return decision

    monkeypatch.setattr(worker, "evaluate_gate", rendezvous)
    pool = WorkerPool(app, concurrency=2)
    with ThreadPoolExecutor(max_workers=2) as threads:
        assert all(threads.map(pool.run_once, ["single-worker", "cross-worker"]))

    operations = [app.ops.get("demo", oid) for oid in operation_ids.values()]
    assert sorted(op.state for op in operations) == ["failed", "succeeded"]
    winner = next(op for op in operations if op.state == "succeeded")
    loser = next(op for op in operations if op.state == "failed")
    assert f"alembic_chain_conflict:{DATA}:heads=2,broken=0" in loser.error
    repo = Path(spec.config["verify"]["repo_path"])
    main = subprocess.check_output(["git", "-C", repo, "rev-parse", "refs/heads/main"], text=True).strip()
    assert main == winner.result["merge"]["new_head_sha"]
    assert winner.result["merge"]["old_base_sha"] == base
    assert inspect_alembic_chain_in_git(repo, main, versions_dir=DATA).heads == (winner.aggregate_key,)


def test_frozen_rename_reports_both_paths_and_owner_action(chains, tmp_path):
    spec, work, base = chains
    app = delivery_app(spec, tmp_path)
    source, destination = f"{BASELINE}/foo.py", f"{DATA}/foo.py"
    (work / source).rename(work / destination)
    head = _push_feature(work, base, "move", {}, "move unchanged baseline migration")
    response = post(app, "land", commit_sha=head, skip_ci_reason="tested locally")
    assert response.status == 202, response.body
    assert set(response.body["changed_files"]) == {source, destination}
    assert WorkerPool(app).run_once()
    op = app.ops.get("demo", response.body["operation"]["operation_id"])
    assert op.state == "failed"
    assert_owner_action(op.result["decision"], f"frozen_migration_prefix_modified:{BASELINE}")


@pytest.mark.parametrize("endpoint", ["deliver", "land"])
def test_pr_without_repo_cannot_merge_frozen_paths(chains, tmp_path, endpoint, monkeypatch):
    from dcp.providers.github import GitHubPRSnapshot

    spec, _, head = chains
    spec = replace(spec, provider="github", config={**spec.config, "verify": {"commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]}})
    app = delivery_app(spec, tmp_path)
    snapshot = GitHubPRSnapshot(
        repository_id=spec.repository_id,
        pr_number=1,
        state="OPEN",
        merged=False,
        head_sha=head,
        base_sha=head,
        base_branch="main",
        changed_files=(),
        review_threads=(),
        reviews=(),
        comments=(),
    )
    monkeypatch.setattr(app.github, "fetch_pr_snapshot", lambda spec, pr_number: snapshot)
    monkeypatch.setattr(app.github, "merge_pr_exact_sha", lambda *a, **kw: pytest.fail("unexpected PR merge"))
    options = {"skip_ci_reason": "tested locally"} if endpoint == "land" else {}
    response = post(app, endpoint, aggregate_key="pr:1", pr_number=1, commit_sha=head,
                    changed_files=[], changed_files_verified=True, **options)
    assert response.status == 202, response.body
    assert WorkerPool(app).run_once()
    op = app.ops.get("demo", response.body["operation"]["operation_id"])
    assert op.payload["changed_files_verified"] is False
    assert op.state == "failed", op.error
    assert_owner_action(op.result["decision"], "frozen_migration_diff_unavailable")


def test_verified_empty_diff_with_frozen_prefixes(chains, tmp_path):
    spec, _, base = chains
    app = delivery_app(spec, tmp_path)
    response = post(app, "land", commit_sha=base, expected_base_sha=base, skip_ci_reason="tested locally")
    assert response.status == 202, response.body
    assert WorkerPool(app).run_once()
    op = app.ops.get("demo", response.body["operation"]["operation_id"])
    assert op.payload["changed_files"] == []
    assert op.payload["changed_files_verified"] is True
    assert op.result["merge"]["reason"] == "already_at_commit"
    assert op.result["merge"]["new_head_sha"] == base
    assert op.state == "succeeded", op.error


def test_unavailable_git_diff_with_pinned_base(chains, tmp_path, monkeypatch):
    spec, _, base = chains
    app = delivery_app(spec, tmp_path)
    def unreadable_diff(*args):
        raise OSError("git diff unavailable")

    monkeypatch.setattr(app.workspaces, "changed_files_between", unreadable_diff)
    response = post(app, "land", expected_base_sha=base, commit_sha=base, skip_ci_reason="tested locally")
    assert response.status == 503, response.body
    assert response.body.get("error") == "authoritative_diff_unavailable"
    assert not WorkerPool(app).run_once()
