"""Score the reviewed nodes against the exact branch version used for the Git write."""
import json
from contextlib import contextmanager

import pytest

from dcp.pipeline import merge
from dcp.pipeline.goal_catalog import load_project_goal_catalog
from test_batch2_p1_reliability import apply_passes, catalog_app, request
from test_land_fencing import _git


@pytest.mark.parametrize("field", ["outcome", "weight", "tasks", "issues"])
@pytest.mark.parametrize("at_lock", [False, True])
def test_review_awards_only_unchanged_targets(tmp_path, monkeypatch, field, at_lock):
    long_outcome = "x" * 250
    nodes = [{"id": nid, "weight": 3, "earned": 1, "tasks": ["A"], "outcome": long_outcome}
             for nid in ("stable", "changed")]
    app = catalog_app(tmp_path, nodes, ["A"])
    start = request(app, "POST", "acceptance/run-state", {"status": "running", "run_id": "review", "task_ids": ["A"]})
    assert start.status == 200
    snap = app._capture_review_snapshots("demo", ["A"])["A"]
    # The CLI sends IDs. The authoritative hashes come from the persisted run-start snapshot.
    snap.pop("node_target_hashes")
    def edit_catalog():
        work = tmp_path / "work"
        path = work / "docs/catalog.json"
        catalog = json.loads(path.read_text())
        catalog["groups"][0]["nodes"][1][field] = {
            "outcome": long_outcome + " changed", "weight": 7, "tasks": ["A", "B"], "issues": [17],
        }[field]
        path.write_text(json.dumps(catalog))
        _git(work, "commit", "-am", "change reviewed target")
        _git(work, "push", "origin", "main")

    if at_lock:
        lock = merge.branch_merge_lock
        @contextmanager
        def race(pid, branch, repo_path):
            edit_catalog()
            with lock(pid, branch, repo_path):
                yield
        monkeypatch.setattr(merge, "branch_merge_lock", race)
    else:
        edit_catalog()
    settlement = apply_passes(app, ["A"], {"A": snap})["A"]
    assert settlement["action"] == "partially_accepted_pending_new_bindings"
    assert settlement["node_ids"] == ["stable"] and settlement["unreviewed_node_ids"] == ["changed"]
    assert app.tasks.get("demo", "A").state == "awaiting_acceptance"
    catalog = load_project_goal_catalog(app.projects.get("demo").spec)
    assert {node.node_id: node.earned for node in catalog.all_nodes()} == {"stable": 3, "changed": 1}


def test_git_award_requires_same_catalog_branch_as_reader(tmp_path):
    app = catalog_app(tmp_path, [{"id": "N", "weight": 2, "tasks": ["A"]}], ["A"])
    spec = app.projects.get("demo").spec
    repo = tmp_path / "repo.git"
    _git(repo, "branch", "goals", "main")
    spec.config["goal_catalog"]["ref"] = "refs/heads/goals"
    app.projects.update_config(spec)
    before = _git(repo, "show-ref", "--heads")
    response = request(app, "POST", "goal-catalog/award", {"node_ids": ["N"], "evidence": "review"})
    assert response.status == 400 and "goal_catalog.ref" in response.body["message"]
    assert before == _git(repo, "show-ref", "--heads")

    # Without an explicit read ref the merge target is the common default.
    del spec.config["goal_catalog"]["ref"]
    spec.config.setdefault("merge", {})["target_branch"] = "goals"
    app.projects.update_config(spec)
    reply = request(app, "POST", "goal-catalog/award", {"node_ids": ["N"], "evidence": "review"})
    assert reply.status == 200 and reply.body["award"]["awarded"]
    assert load_project_goal_catalog(spec).source_commit == _git(repo, "rev-parse", "goals")
    assert _git(repo, "rev-parse", "main") != _git(repo, "rev-parse", "goals")


def test_legacy_id_only_pass_cannot_auto_award(tmp_path):
    app = catalog_app(tmp_path, [{"id": "N", "weight": 2, "tasks": ["A"]}], ["A"])
    snapshot = app._capture_review_snapshots("demo", ["A"])
    snapshot["A"].pop("node_target_hashes")
    tip = _git(tmp_path / "repo.git", "rev-parse", "main")
    result = apply_passes(app, ["A"], snapshot)["A"]
    assert result["action"] == "stale_review_requeue_needed"
    assert result["unreviewed_node_ids"] == ["N"]
    assert _git(tmp_path / "repo.git", "rev-parse", "main") == tip


def test_unrelated_catalog_edit_does_not_invalidate_review(tmp_path):
    app = catalog_app(tmp_path, [{"id": "A1", "weight": 2, "tasks": ["A"]},
                                 {"id": "B1", "weight": 1, "tasks": ["B"]}], ["A"])
    snapshots = app._capture_review_snapshots("demo", ["A"])
    work = tmp_path / "work"
    path = work / "docs/catalog.json"
    catalog = json.loads(path.read_text())
    catalog["groups"][0]["nodes"][1]["outcome"] = "unrelated change"
    path.write_text(json.dumps(catalog))
    _git(work, "commit", "-am", "edit unrelated goal")
    _git(work, "push", "origin", "main")
    assert apply_passes(app, ["A"], snapshots)["A"]["action"] == "accepted"
    nodes = load_project_goal_catalog(app.projects.get("demo").spec).all_nodes()
    assert [n.earned for n in nodes] == [2, 0] and nodes[1].outcome == "unrelated change"


def test_stale_sibling_pass_reenters_review(tmp_path):
    from dcp.pipeline.goal_catalog import reconcile_goal_alignment

    app = catalog_app(tmp_path, [{"id": "N", "weight": 1, "tasks": ["A", "B"]}], ["A", "B"])
    snapshots = app._capture_review_snapshots("demo", ["A"])
    assert apply_passes(app, ["A"], snapshots)["A"]["action"] == "passed_waiting_sibling_tasks"
    work = tmp_path / "work"
    path = work / "docs/catalog.json"
    catalog = json.loads(path.read_text())
    catalog["groups"][0]["nodes"][0]["outcome"] = "new obligation"
    path.write_text(json.dumps(catalog))
    _git(work, "commit", "-am", "change shared goal")
    _git(work, "push", "origin", "main")
    reconcile_goal_alignment(app.projects, app.tasks, "demo")
    queue = app._acceptance_status_dict("demo")["trigger"]
    assert "A" not in queue["unclassified_task_ids"]
    result = apply_passes(app, ["B"], app._capture_review_snapshots("demo", ["B"]))
    assert result["B"]["waiting_siblings"] == {"N": ["A"]}
    assert apply_passes(app, ["A"], app._capture_review_snapshots("demo", ["A"]))["A"]["action"] == "accepted"
