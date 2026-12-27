"""Protected catalogs are checked against the tree that would actually land."""
from contextlib import contextmanager
import json

import pytest

from dcp.core import TaskSpec
from dcp.server import WorkerPool, worker
from test_land_fencing import _git
from test_path_scope_option_c import _land, _setup_app
from test_task_update_and_catalog_governance import _commit_on_branch, _init_protected_catalog_repo


CATALOG = "docs/acceptance-catalog.json"
PROTECTED = {"repo_relpath": CATALOG, "require_explicit_catalog_accept": True}


def _submit(app, head):
    app.tasks.add_task("demo", TaskSpec("T", "Update", owned_paths=("app.py", "docs")))
    claim = app.tasks.claim_task("demo", "T", owner_thread="dev", harness="codex")
    receipt = _land(app, claim, head)
    assert receipt.status == 202, receipt.body
    return receipt.body["operation"]["operation_id"]


def _run(app, op_id):
    assert WorkerPool(app).run_once(run_maintenance=False)
    return app.ops.get("demo", op_id)


@pytest.mark.parametrize("strategy", ["merge", "squash"])
def test_concurrent_catalog_update_belongs_to_main(tmp_path, strategy):
    bare, work, base, catalog = _init_protected_catalog_repo(tmp_path)
    head = _commit_on_branch(work, "topic", {"app.py": "value = 1\n"}, "candidate")
    app = _setup_app(tmp_path, bare, extra_cfg={
        "goal_catalog": PROTECTED,
        "merge": {"strategy": strategy, "target_branch": "main", "local_only": True},
    })
    op_id = _submit(app, head)
    catalog["goal_summary"] = "New goal"
    live = _commit_on_branch(work, "main", {CATALOG: json.dumps(catalog)}, "independent governance")
    op = _run(app, op_id)
    assert op.state == "succeeded", op.error
    assert op.payload["authoritative_base_sha"] == base
    proof = op.result["merge_preview"]
    assert proof["base_sha"] == live and proof["commit_sha"] == head
    assert proof["tree_oid"] == _git(bare, "rev-parse", "main^{tree}")
    assert _git(bare, "rev-parse", "main^1") == live
    assert _git(bare, "diff", "--name-only", live, "main") == "app.py"
    assert json.loads(_git(bare, "show", f"main:{CATALOG}")) == catalog


@pytest.mark.parametrize("change", ["edit", "delete", "rename"])
def test_worker_rechecks_task_catalog_change_after_enqueue(tmp_path, change):
    bare, work, base, catalog = _init_protected_catalog_repo(tmp_path)
    app = _setup_app(tmp_path, bare)
    files = {CATALOG: json.dumps(catalog) if change == "edit" else None}
    if change == "rename":
        files["docs/moved.json"] = (work / CATALOG).read_text()
    head = _commit_on_branch(work, "topic", files, change)
    op_id = _submit(app, head)
    # Simulate a previously queued operation that did not pass through today's router guard.
    spec = app.projects.get("demo").spec
    spec.config["goal_catalog"] = PROTECTED
    app.projects.update_config(spec)
    op = _run(app, op_id)
    assert op.state == "failed" and "self-grading blocked" in (op.error or "")
    assert _git(bare, "rev-parse", "main") == base


@pytest.mark.parametrize("missing", ["base_sha", "commit_sha", "tree_oid", "strategy", "basis", "proof"])
def test_missing_or_stale_catalog_evidence_stops_before_cas(tmp_path, monkeypatch, missing):
    bare, work, base, _ = _init_protected_catalog_repo(tmp_path)
    head = _commit_on_branch(work, "topic", {"app.py": "value = 1\n"}, "candidate")
    app = _setup_app(tmp_path, bare, extra_cfg={"goal_catalog": PROTECTED})
    op_id = _submit(app, head)
    checked_window = worker.merge_preview.checked_window

    @contextmanager
    def damaged_window(app, spec, plugin, op, cancel, observations, *args, **kwargs):
        with checked_window(app, spec, plugin, op, cancel, observations, *args, **kwargs) as stop:
            assert stop is None
            if missing == "proof":
                observations.pop("merge_preview")
            elif missing == "basis":
                observations["merge_preview"].pop("basis")
            else:
                observations["merge_preview"][missing] = "0" * 40
            yield stop

    monkeypatch.setattr(worker.merge_preview, "checked_window", damaged_window)
    monkeypatch.setattr(worker, "merge_local_cas", lambda *a, **kw: pytest.fail("started CAS"))
    op = _run(app, op_id)
    assert op.state == "failed" and "catalog governance check failed" in (op.error or "")
    assert _git(bare, "rev-parse", "main") == base


def test_catalog_check_does_not_replace_cas(tmp_path, monkeypatch):
    bare, work, base, catalog = _init_protected_catalog_repo(tmp_path)
    head = _commit_on_branch(work, "topic", {"app.py": "value = 1\n"}, "candidate")
    other = _commit_on_branch(work, "concurrent", {CATALOG: json.dumps(catalog)}, "governance")
    app = _setup_app(tmp_path, bare, extra_cfg={"goal_catalog": PROTECTED})
    op_id = _submit(app, head)
    merge = worker.merge_local_cas

    def advance_target(*args, **kwargs):
        _git(bare, "update-ref", "refs/heads/main", other, base)
        return merge(*args, **kwargs)

    monkeypatch.setattr(worker, "merge_local_cas", advance_target)
    op = _run(app, op_id)
    assert op.state == "failed" and op.result["base_branch_moved"]
    assert _git(bare, "rev-parse", "main") == other
