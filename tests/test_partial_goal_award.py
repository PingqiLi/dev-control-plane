"""Tests for node-level partial acceptance catalog award (API, UI, RBAC, and CLI)."""

from __future__ import annotations

import json
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest

from dcp.cli.main import main as cli_main
from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.core.auth import Authenticator
from dcp.server.app import ControlPlaneApp


@contextmanager
def watch_catalog_io(monkeypatch, db, *, before_write=None):
    """Observe the real writer and loader, including the default bound at function definition."""
    from dcp.pipeline import goal_catalog
    from dcp.server.routers import acceptance, tasks
    from dcp.server.services import acceptance_verdicts

    held = threading.local()
    calls = {"writes": 0, "loads": [], "git": [], "under_lock": []}
    original_write = db.write
    original_load = goal_catalog.load_project_goal_catalog
    original_run = subprocess.run

    @contextmanager
    def write():
        if before_write:
            before_write(calls)
        with original_write() as conn:
            calls["writes"] += 1
            held.active = True
            try:
                yield conn
            finally:
                held.active = False

    def load(spec):
        if getattr(held, "active", False):
            calls["under_lock"].append("load_project_goal_catalog")
        catalog = original_load(spec)
        calls["loads"].append(catalog)
        return catalog

    def run(args, *pos, **kwargs):
        if Path(args[0]).name == "git":
            calls["git"].append(args)
            if getattr(held, "active", False):
                calls["under_lock"].append(args)
        return original_run(args, *pos, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(db, "write", write)
        mp.setattr(subprocess, "run", run)
        for module in (goal_catalog, acceptance, tasks, acceptance_verdicts):
            mp.setattr(module, "load_project_goal_catalog", load)
        mp.setitem(goal_catalog.completion_requirements.__kwdefaults__, "catalog_loader", load)
        yield calls
    assert calls["under_lock"] == []


def _init_bare_catalog_repo(tmp_path: Path) -> Path:
    bare = tmp_path / "canonical.git"
    work = tmp_path / "seed-work"
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "seed"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "seed@example.test"], check=True, capture_output=True)

    cat_file = work / "docs/acceptance-catalog.json"
    cat_file.parent.mkdir(parents=True, exist_ok=True)
    catalog = {
        "schema_version": 1,
        "version": "1.0",
        "updated_at": "2026-11-24T00:00:00Z",
        "gate_label": "Go-Live Line",
        "groups": [
            {
                "id": "O",
                "code": "OPS",
                "name": "Ops",
                "nodes": [
                    {
                        "id": "O-02",
                        "code": "OPS-02",
                        "kind": "result",
                        "weight": 2,
                        "earned": 0,
                        "issues": [101],
                        "outcome": "Alert delivery verified",
                        "evidence": None,
                    },
                    {
                        "id": "O-03",
                        "code": "OPS-03",
                        "kind": "result",
                        "weight": 2,
                        "earned": 0,
                        "issues": [101, 102],
                        "outcome": "Auto recovery verified",
                        "evidence": None,
                    },
                ],
            },
            {
                "id": "T",
                "code": "TRADE",
                "name": "Trade",
                "nodes": [
                    {
                        "id": "T-05",
                        "code": "TRADE-05",
                        "kind": "result",
                        "weight": 3,
                        "earned": 0,
                        "issues": [103, 104],
                        "outcome": "Dead-man switch and release safety",
                        "evidence": None,
                    },
                ],
            },
            {
                "id": "F",
                "code": "LIVE",
                "name": "Final",
                "nodes": [
                    {
                        "id": "F-01",
                        "code": "LIVE-01",
                        "kind": "result",
                        "weight": 1,
                        "earned": 0,
                        "issues": [101, 102, 103],
                        "outcome": "Shared final pre-check",
                        "evidence": None,
                    },
                ],
            },
        ],
    }
    cat_file.write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "seed catalog"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "main"], check=True, capture_output=True)
    return bare


def _make_app(tmp_path: Path, bare: Path, *, with_auth: bool = False) -> tuple[ControlPlaneApp, dict[str, str]]:
    db = StateDB(tmp_path / "state.sqlite3")
    headers: dict[str, str] = {}
    auth = None
    if with_auth:
        auth = Authenticator.from_dict(
            {
                "principals": [
                    {
                        "name": "operator",
                        "token_env": "OP_TOKEN",
                        "projects": ["demo"],
                        "scopes": ["projects:read", "projects:write", "tasks:read", "tasks:write"],
                    },
                    {
                        "name": "worker",
                        "token_env": "WK_TOKEN",
                        "projects": ["demo"],
                        "scopes": ["tasks:read", "tasks:write"],
                    },
                ]
            },
            environ={"OP_TOKEN": "operator-secret-token-1234", "WK_TOKEN": "worker-secret-token-5678"},
        )
        headers = {
            "operator": "Bearer operator-secret-token-1234",
            "worker": "Bearer worker-secret-token-5678",
        }
    app = ControlPlaneApp(db, auth=auth)
    spec = ProjectSpec(
        project_id="demo",
        provider="github",
        host="github.com",
        repository_id="900",
        repository_slug="org/demo",
        default_branch="main",
        adapter="generic.v1",
        config={
            "goal_catalog": {
                "repo_relpath": "docs/acceptance-catalog.json",
                "repo_path": str(bare),
                "require_explicit_catalog_accept": True,
            },
            "review": {"post_land": {
                "human_signoff_items": ["F-01"],
                "manual_acceptance_tasks": ["gh-101", "gh-103"],
            }},
        },
    )
    app.projects.register(spec)
    # Seed awaiting_acceptance tasks: gh-101 binds O-02, O-03, F-01; gh-104 binds ONLY T-05
    for tid, num, title in [
        ("gh-101", 101, "Ops alerts and recovery"),
        ("gh-103", 103, "Trade execution hardening"),
        ("gh-104", 104, "Release queue standalone"),
    ]:
        app.tasks.add_task(
            "demo",
            TaskSpec(task_id=tid, title=title, context={"issue_number": num}),
        )
        tok = app.tasks.claim_task("demo", tid, owner_thread="w1", harness="codex", lease_seconds=600)
        app.tasks.mark_awaiting_acceptance(
            "demo", tid, expected_claim_token=tok.claim_token, summary={"commit_sha": "abc"}
        )
    app.dispatch(
        "POST",
        "/v1/projects/demo/goal-catalog/reconcile",
        headers={"authorization": headers["operator"]} if with_auth else None,
        raw_body=b"{}",
    )
    return app, headers


def test_partial_node_award_updates_only_selected_nodes_and_preserves_open_tasks(tmp_path: Path) -> None:
    bare = _init_bare_catalog_repo(tmp_path)
    app, _ = _make_app(tmp_path, bare)

    # Award O-02 and O-03 with per-node evidence, leaving F-01 and T-05 unaccepted
    resp = app.dispatch(
        "POST",
        "/v1/projects/demo/goal-catalog/award",
        raw_body=json.dumps(
            {
                "node_ids": ["O-02", "O-03"],
                "node_evidence": {
                    "O-02": "docs/reports/o02.json @ 1111111",
                    "O-03": "docs/reports/o03.json @ 2222222",
                },
            }
        ).encode("utf-8"),
    )
    assert resp.status == 200, resp.body
    body = resp.body
    assert body["award"]["awarded"] is True
    assert body["award"]["node_ids"] == ["O-02", "O-03"]
    assert body["award"]["actor"] == "dcp-operator-signoff"
    assert body["completed_tasks"] == []
    assert body["goal_catalog"]["earned_weight"] == 4
    assert body["goal_catalog"]["remaining_weight"] == 4

    # Verify canonical bare repo JSON has per-node evidence and F-01 untouched
    raw_cat = json.loads(
        subprocess.check_output(["git", "--git-dir", str(bare), "show", "main:docs/acceptance-catalog.json"], text=True)
    )
    nodes = {n["id"]: n for g in raw_cat["groups"] for n in g["nodes"]}
    assert nodes["O-02"]["earned"] == 2
    assert nodes["O-02"]["evidence"] == "docs/reports/o02.json @ 1111111"
    assert nodes["O-03"]["earned"] == 2
    assert nodes["O-03"]["evidence"] == "docs/reports/o03.json @ 2222222"
    assert nodes["T-05"]["earned"] == 0
    assert nodes["F-01"]["earned"] == 0

    # gh-101 MUST stay awaiting_acceptance because shared F-01 is still unaccepted!
    t101 = app.tasks.get("demo", "gh-101")
    assert t101.state == "awaiting_acceptance"
    unacc_101 = [x["id"] for x in t101.context["goal_alignment"]["unaccepted_items"]]
    assert unacc_101 == ["F-01"]

    # Now award T-05: gh-104 (only T-05) auto-promotes to done via reconcile, while gh-103 (T-05+F-01) stays open!
    resp2 = app.dispatch(
        "POST",
        "/v1/projects/demo/goal-catalog/award",
        raw_body=json.dumps(
            {
                "node_ids": ["T-05"],
                "evidence": "docs/reports/t05.json @ 3333333",
            }
        ).encode("utf-8"),
    )
    assert resp2.status == 200, resp2.body
    assert resp2.body["goal_catalog"]["earned_weight"] == 7
    assert [c["task_id"] for c in resp2.body["completed_tasks"]] == ["gh-104"]
    assert app.tasks.get("demo", "gh-104").state == "done"
    assert app.tasks.get("demo", "gh-103").state == "awaiting_acceptance"
    assert [x["id"] for x in app.tasks.get("demo", "gh-103").context["goal_alignment"]["unaccepted_items"]] == ["F-01"]


def test_partial_node_award_enforces_rbac_and_validation(tmp_path: Path) -> None:
    bare = _init_bare_catalog_repo(tmp_path)
    app, hdrs = _make_app(tmp_path, bare, with_auth=True)

    # Worker with only tasks:write (no projects:write) MUST be rejected with 403
    r_forbid = app.dispatch(
        "POST",
        "/v1/projects/demo/goal-catalog/award",
        headers={"authorization": hdrs["worker"]},
        raw_body=json.dumps({"node_ids": ["O-02"], "evidence": "fake"}).encode("utf-8"),
    )
    assert r_forbid.status == 403

    # Missing evidence -> 400
    r_no_ev = app.dispatch(
        "POST",
        "/v1/projects/demo/goal-catalog/award",
        headers={"authorization": hdrs["operator"]},
        raw_body=json.dumps({"node_ids": ["O-02"]}).encode("utf-8"),
    )
    assert r_no_ev.status == 400

    # Unknown node ID -> 400 and zero commits written
    before_head = subprocess.check_output(["git", "--git-dir", str(bare), "rev-parse", "main"], text=True).strip()
    r_unk = app.dispatch(
        "POST",
        "/v1/projects/demo/goal-catalog/award",
        headers={"authorization": hdrs["operator"]},
        raw_body=json.dumps({"node_ids": ["O-02", "NO-SUCH-NODE"], "evidence": "verified"}).encode("utf-8"),
    )
    assert r_unk.status == 400
    assert "NO-SUCH-NODE" in str(r_unk.body)
    after_head = subprocess.check_output(["git", "--git-dir", str(bare), "rev-parse", "main"], text=True).strip()
    assert after_head == before_head

    # Operator with projects:write succeeds
    r_ok = app.dispatch(
        "POST",
        "/v1/projects/demo/goal-catalog/award",
        headers={"authorization": hdrs["operator"]},
        raw_body=json.dumps({"node_ids": ["O-02"], "evidence": "verified by operator"}).encode("utf-8"),
    )
    assert r_ok.status == 200
    assert r_ok.body["authorized_by"] == "operator"


def test_ui_renders_node_award_buttons_and_cli_awards_nodes(tmp_path: Path, capsys) -> None:
    bare = _init_bare_catalog_repo(tmp_path)
    app, _ = _make_app(tmp_path, bare)

    # TaskBoard HTML renders per-node award buttons with zero inline styles
    board_html = app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode("utf-8")
    assert 'style="' not in board_html
    assert "js-award-goal-node" in board_html
    assert 'data-node-id="O-02"' in board_html
    assert 'data-node-id="F-01"' in board_html

    # Card links use the catalog ID even when the displayed group code differs.
    assert 'href="/ui/projects/demo?view=scorecard&amp;group=O#goal-scorecard"' in board_html
    group_resp = app.dispatch("GET", "/ui/projects/demo", query={"view": "scorecard", "group": "O"})
    assert group_resp.status == 200
    group_page = group_resp.raw_bytes.decode()
    scorecard = group_page.split('id="goal-scorecard"', 1)[1].split("</section>", 1)[0]
    assert "OPS-02" in scorecard and "OPS-03" in scorecard
    assert "LIVE-01" not in scorecard
    assert 'href="/ui/projects/demo?view=scorecard#goal-scorecard"' in scorecard

    # Task detail fragment also renders per-node award buttons and human-signoff badge on F-01
    det = app.dispatch("GET", "/ui/api/projects/demo/tasks/gh-101/detail")
    assert det.status == 200
    det_html = det.body["html"]
    assert "js-award-goal-node" in det_html
    assert 'data-node-id="O-02"' in det_html
    assert 'data-human-signoff="1"' in det_html

    # UI endpoint awards single node cleanly
    ui_res = app.dispatch(
        "POST",
        "/ui/api/projects/demo/goal-catalog/award",
        raw_body=json.dumps({"node_ids": ["O-02"], "evidence": "UI operator verification"}).encode("utf-8"),
    )
    assert ui_res.status == 200
    assert ui_res.body["award"]["node_ids"] == ["O-02"]

    # CLI `dcp --db ... acceptance award --evidence-file ...` works end-to-end
    ev_file = tmp_path / "ev.json"
    ev_file.write_text(json.dumps({"O-03": "CLI verified O-03", "T-05": "CLI verified T-05"}), encoding="utf-8")
    rc = cli_main(
        [
            "--db",
            str(tmp_path / "state.sqlite3"),
            "acceptance",
            "award",
            "--project",
            "demo",
            "--nodes",
            "O-03,T-05",
            "--evidence-file",
            str(ev_file),
        ]
    )
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["award"]["awarded"] is True
    assert cli_out["award"]["node_ids"] == ["O-03", "T-05"]
    assert cli_out["award"]["node_codes"] == ["OPS-03", "TRADE-05"]
    assert cli_out["goal_catalog"]["earned_weight"] == 7


def test_reconcile_and_ui_migrate_legacy_completion_summary_codes(tmp_path: Path) -> None:
    """Reconciliation and UI task details both normalize legacy completion_summary IDs to semantic codes."""
    from dcp.pipeline.goal_catalog import reconcile_goal_alignment
    from dcp.server.ui import render_task_details_html

    renamed_catalog = {
        "version": "v2",
        "gate_label": "Go-Live",
        "groups": [
            {
                "id": "OPS",
                "code": "OPS",
                "name": "Ops",
                "nodes": [
                    {"id": "OPS-03", "code": "OPS-03", "kind": "result", "weight": 2, "earned": 2, "issues": [1874, 1879], "outcome": "ops3"},
                ],
            },
            {
                "id": "LIVE",
                "code": "LIVE",
                "name": "Live",
                "nodes": [
                    {"id": "LIVE-01", "code": "LIVE-01", "kind": "result", "weight": 3, "earned": 3, "issues": [1874], "outcome": "live1"},
                    {"id": "LIVE-03", "code": "LIVE-03", "kind": "result", "weight": 3, "earned": 0, "issues": [1874], "outcome": "live3"},
                ],
            },
            {
                "id": "RESEARCH",
                "code": "RESEARCH",
                "name": "Research",
                "nodes": [
                    {"id": "RESEARCH-02", "code": "RESEARCH-02", "kind": "result", "weight": 4, "earned": 0, "issues": [2151], "outcome": "res2"},
                ],
            },
        ],
    }

    db = StateDB(tmp_path / "state.sqlite3")
    app = ControlPlaneApp(db, auth=None)
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="github",
            host="github.com",
            repository_id="901",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={"goal_catalog": {"inline": renamed_catalog}},
        )
    )

    app.tasks.add_task("demo", TaskSpec(task_id="gh-1874", title="Env recovery", context={"issue_number": 1874}))
    app.tasks.mark_awaiting_acceptance(
        "demo",
        "gh-1874",
        summary={"commit_sha": "55e78db", "awaiting_goal_items": ["O-03", "F-01", "F-03"]},
    )

    app.tasks.add_task("demo", TaskSpec(task_id="gh-2151", title="Research loop", context={"issue_number": 2151}))
    app.tasks.mark_awaiting_acceptance(
        "demo",
        "gh-2151",
        summary={"commit_sha": "1111111", "awaiting_goal_items": ["R-02", "F-01"]},
    )
    app.tasks.requeue_task("demo", "gh-2151", note="rework needed")
    app.tasks.block_task("demo", "gh-2151", reason="waiting")

    app.tasks.add_task("demo", TaskSpec(task_id="gh-1879", title="Ops done", context={"issue_number": 1879}))
    app.tasks.complete_task(
        "demo",
        "gh-1879",
        summary={"commit_sha": "2222222", "awaiting_goal_items": ["O-03"], "goal_items_accepted": ["O-03"]},
    )

    det = app.dispatch("GET", "/ui/api/projects/demo/tasks/gh-1874/detail")
    assert det.status == 200
    det_html = det.body["html"]
    assert "LIVE-03" in det_html
    assert '"O-03"' not in det_html and '"F-01"' not in det_html and '"F-03"' not in det_html

    html_award = render_task_details_html(
        {
            "task_id": "gh-999",
            "title": "Done with legacy award",
            "state": "done",
            "priority": 10,
            "context": {
                "completion_summary": {
                    "awaiting_goal_items": ["O-03"],
                    "goal_items_accepted": ["O-03"],
                    "award": {"awarded": True, "node_ids": ["O-03"]},
                }
            },
        },
        active_pid="demo",
        task_state_map={"gh-999": "done"},
        node_code_by_id={"O-03": "OPS-03"},
    )
    assert "OPS-03" in html_award and '"O-03"' not in html_award

    reconcile_goal_alignment(app.projects, app.tasks, "demo")
    t1874 = app.tasks.get("demo", "gh-1874")
    t2151 = app.tasks.get("demo", "gh-2151")
    t1879 = app.tasks.get("demo", "gh-1879")

    assert t1874.context["completion_summary"]["awaiting_goal_items"] == ["LIVE-03"]
    assert t2151.context["completion_summary"]["awaiting_goal_items"] == ["RESEARCH-02"]
    assert "awaiting_goal_items" not in t1879.context["completion_summary"]
    assert t1879.context["completion_summary"]["goal_items_accepted"] == ["OPS-03"]



def test_reconcile_promotes_then_leaves_aligned_board_read_only(tmp_path, monkeypatch):
    from dcp.pipeline.goal_catalog import reconcile_goal_alignment
    from test_batch2_p1_reliability import catalog_app

    app = catalog_app(tmp_path, [{"id": "N", "weight": 1, "earned": 1, "tasks": ["A"]}], ["A"])
    reconcile_goal_alignment(app.projects, app.tasks, "demo", promote_accepted=False)
    with watch_catalog_io(monkeypatch, app.db) as calls:
        promoted = reconcile_goal_alignment(app.projects, app.tasks, "demo")
        assert promoted["reconciled"]["promoted_to_done"] == ["A"]
        assert len(calls["loads"]) == 1
        writes, git_reads = calls["writes"], len(calls["git"])
        assert writes and git_reads
        aligned = reconcile_goal_alignment(app.projects, app.tasks, "demo")
        assert aligned["reconciled"]["annotated"] == 0
        assert calls["writes"] == writes
        assert len(calls["loads"]) == 2
        assert len(calls["git"]) == git_reads + 1  # only rev-parse to locate the cached catalog


@pytest.mark.parametrize("action", ["review", "approve_accept", "accept_and_split_followup"])
def test_review_and_decisions_settle_against_awarded_catalog(tmp_path, monkeypatch, action):
    from dcp.server.services import reviewed_task as acceptance, task_decisions as tasks
    from test_batch2_p1_reliability import apply_passes, catalog_app, request

    app = catalog_app(tmp_path, [{"id": "N", "weight": 1, "tasks": ["A"]}], ["A"])
    spec = app.projects.get("demo").spec
    if action == "approve_accept":
        spec.config.setdefault("review", {})["post_land"] = {"human_signoff_items": ["N"]}
        app.projects.update_config(spec)
    snaps = app._capture_review_snapshots("demo", ["A"])
    if action == "approve_accept":
        assert apply_passes(app, ["A"], snaps)["A"]["action"] == "awaiting_human_signoff"

    # Leave the reviewed task for the explicit settlement path, as happens for umbrella tasks.
    reconcile = acceptance.reconcile_goal_alignment
    def annotate(*args, **kwargs):
        return reconcile(*args, **{**kwargs, "promote_accepted": False})
    monkeypatch.setattr(acceptance, "reconcile_goal_alignment", annotate)

    settling = action != "review"
    if action == "review":
        complete_reviewed = acceptance.complete_reviewed_task

        def settle_review(*args, **kwargs):
            nonlocal settling
            settling = True
            return complete_reviewed(*args, **kwargs)

        monkeypatch.setattr(acceptance, "complete_reviewed_task", settle_review)

    module = acceptance if action == "review" else tasks
    award = module.award_catalog_nodes_commit
    award_count = 0
    reload_after_award = False

    def counted_award(*args, **kwargs):
        nonlocal award_count
        award_count += 1
        result = award(*args, **kwargs)
        assert result["awarded"]
        return result

    def change_project_after_award(calls):
        nonlocal reload_after_award
        if settling and not reload_after_award and award_count and calls["loads"][-1].all_nodes()[0].accepted:
            reload_after_award = True
            app.projects.update_config(spec)

    monkeypatch.setattr(module, "award_catalog_nodes_commit", counted_award)
    with watch_catalog_io(monkeypatch, app.db, before_write=change_project_after_award) as calls:
        if action == "review":
            assert apply_passes(app, ["A"], snaps)["A"]["action"] == "accepted"
        else:
            reply = request(app, "POST", "tasks/A/decision", {"action": action, "custom_note": "verified"})
            assert reply.status == 200, reply.body
            if action == "accept_and_split_followup":
                assert reply.body["followup_task"]["context"]["split_from_task_id"] == "A"
        assert calls["git"] and reload_after_award
    assert award_count == 1
    assert app.tasks.get("demo", "A").state == "done"


def test_reconcile_recomputes_bindings_after_project_changes(tmp_path, monkeypatch):
    from dcp.pipeline.goal_catalog import reconcile_goal_alignment
    from test_batch2_p1_reliability import catalog_app
    from test_task_track_contract import _inline_catalog

    app = catalog_app(tmp_path, [{"id": "previous", "weight": 1, "earned": 1, "tasks": ["A"]}], ["A"])
    changed = False

    def replace_catalog(calls):
        nonlocal changed
        if not changed:
            changed = True
            assert calls["loads"][-1].all_nodes()[0].accepted
            spec = app.projects.get("demo").spec
            spec.config["goal_catalog"] = {"inline": _inline_catalog("A")}
            app.projects.update_config(spec)

    with watch_catalog_io(monkeypatch, app.db, before_write=replace_catalog) as calls:
        report = reconcile_goal_alignment(app.projects, app.tasks, "demo")
        assert len(calls["loads"]) == 2 and calls["git"]
    task = app.tasks.get("demo", "A")
    assert task.state == "awaiting_acceptance"
    assert task.context["goal_alignment"]["all_bound_ids"] == ["OPS-01"]
    assert task.context["completion_summary"]["awaiting_goal_items"] == ["OPS-01"]
    assert report["reconciled"]["promoted_to_done"] == []


def test_split_recomputes_award_and_followup_before_reservation(tmp_path, monkeypatch):
    from test_batch2_p1_reliability import catalog_app, request

    app = catalog_app(tmp_path, [{"id": "new", "weight": 1, "tasks": ["A"]}], ["A"])
    spec = app.projects.get("demo").spec
    git_config = spec.config["goal_catalog"]
    spec.config["goal_catalog"] = {"inline": {"groups": []}}
    app.projects.update_config(spec)
    app.tasks.update_task_context("demo", "A", {"labels": ["cat:area"]})
    changed = False

    def replace_catalog(calls):
        nonlocal changed
        if not changed:
            changed = True
            assert not calls["loads"][-1].all_nodes()
            spec.config["goal_catalog"] = git_config
            spec.config["task_display_prefixes"] = [{"label": "cat:area", "prefix": "AREA"}]
            app.projects.update_config(spec)

    with watch_catalog_io(monkeypatch, app.db, before_write=replace_catalog):
        response = request(app, "POST", "tasks/A/decision", {"action": "accept_and_split_followup", "custom_note": "follow up"})
    assert response.status == 200, response.body
    assert response.body["task"]["state"] == "done"
    assert response.body["award"]["awarded"]
    assert response.body["followup_task"]["task_id"].startswith("AREA-")
    assert len(app.tasks.list_tasks("demo")) == 2


def test_task_only_signoff_reuses_catalog_until_settled(tmp_path, monkeypatch):
    from test_batch2_p1_reliability import apply_passes, catalog_app, request

    app = catalog_app(tmp_path, [{"id": "other", "weight": 1, "tasks": ["B"]}], ["A"])
    spec = app.projects.get("demo").spec
    spec.config.setdefault("review", {})["post_land"] = {"manual_acceptance_tasks": ["A"]}
    app.projects.update_config(spec)
    assert apply_passes(app, ["A"], app._capture_review_snapshots("demo", ["A"]))["A"]["action"] == "awaiting_human_signoff"

    with watch_catalog_io(monkeypatch, app.db) as calls:
        original_complete = app.tasks.complete_task
        def complete(*args, **kwargs):
            assert len(calls["loads"]) == 1
            return original_complete(*args, **kwargs)
        monkeypatch.setattr(app.tasks, "complete_task", complete)
        response = request(app, "POST", "tasks/A/decision", {"action": "approve_accept"})
        assert calls["git"]
    assert response.status == 200, response.body
    assert response.body["award"] is None and response.body["task"]["state"] == "done"


def test_split_retry_keeps_award_bound_to_original_catalog(tmp_path, monkeypatch):
    from dcp.server.services import task_decisions as tasks
    from test_batch2_p1_reliability import catalog_app, request

    node = {"id": "N", "weight": 1, "tasks": ["A"]}
    app = catalog_app(tmp_path, [node], ["A"])
    original_award = tasks.award_catalog_nodes_commit
    awards = []
    def award_then_replace(spec, **kwargs):
        award = original_award(spec, **kwargs)
        awards.append(award)
        assert award["awarded"]
        new_spec = app.projects.get("demo").spec
        new_spec.config["goal_catalog"] = {"inline": {"groups": [{"id": "G", "nodes": [node]}]}}
        app.projects.update_config(new_spec)
        return award

    monkeypatch.setattr(tasks, "award_catalog_nodes_commit", award_then_replace)
    payload = {"action": "accept_and_split_followup", "custom_note": "follow up"}
    with watch_catalog_io(monkeypatch, app.db):
        for _ in range(2):
            response = request(app, "POST", "tasks/A/decision", payload)
            assert response.status == 409 and "unaccepted_goal" in response.body["message"]
            parent, = app.tasks.list_tasks("demo")
            assert parent.context["pending_split_settlement"]["award_complete"]
    assert len(awards) == 1


def test_review_signoff_can_disable_automatic_goal_promotion(tmp_path):
    from dcp.pipeline.goal_catalog import reconcile_goal_alignment
    from test_batch2_p1_reliability import catalog_app

    app = catalog_app(tmp_path, [{"id": "N", "weight": 1, "earned": 1, "tasks": ["A"]}], ["A"])
    spec = app.projects.get("demo").spec
    spec.config.setdefault("review", {})["signoff"] = {"auto_accept_when_goal_awarded": False}
    app.projects.update_config(spec)
    report = reconcile_goal_alignment(app.projects, app.tasks, "demo")
    assert report["reconciled"]["promoted_to_done"] == []
    assert app.tasks.get("demo", "A").state == "awaiting_acceptance"
