"""Consolidation and acceptance review through the public TaskBoard and CLI entry points."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from dcp.cli.main import main
from dcp.core import ConflictError, StateDB, TaskSpec
from dcp.executors import ReviewerCooldownStore
from dcp.pipeline import load_project_goal_catalog
from dcp.server import ControlPlaneApp, WorkerPool
from test_batch2_p1_reliability import request
from test_land_fencing import _git, _init_bare_and_work, _make_project, _push_branch_commit
from test_reviewer_token_efficiency import FINDING, install_reviewer, result
from test_rework_arbitration_ui import _make_app


def cli(app, capsys, command, action, *args):
    rc = main(["--db", str(app.db.path), command, action, "--project", "demo", *args])
    streams = capsys.readouterr()
    assert rc == 0, streams
    return json.loads(streams.out)


@pytest.mark.parametrize(("scope", "state"), [("all", "awaiting_acceptance"), ("goal_only", "done")])
def test_land_persists_authoritative_changed_files(tmp_path, scope, state):
    bare, work, base = _init_bare_and_work(tmp_path)
    files = {f"src/file_{i:02}.py": "changed\n" for i in range(65)}
    head = _push_branch_commit(work, base, "feature", files, "update sources")
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    app.projects.register(_make_project(bare, review_scope=scope))
    app.tasks.add_task("demo", TaskSpec("A", "Work", owned_paths=("src",)))
    task = app.tasks.claim_task("demo", "A", owner_thread="worker", harness="human")
    resp = request(app, "POST", "land", {
        "commit_sha": head, "task_id": "A", "claim_token": task.claim_token,
        "skip_ci_reason": "verified locally",
    })
    assert resp.status == 202, resp.body
    assert WorkerPool(app).run_once("worker", run_maintenance=False)
    landed = app.tasks.get("demo", "A")
    assert landed.state == state
    assert landed.context["completion_summary"]["changed_files"] == sorted(files)[:64]


def test_proposal_bucket_normalizes_paths_guards_catalog_and_deduplicates(tmp_path):
    cat = "docs/catalog.json"
    app = _make_app(tmp_path, config={"goal_catalog": {"repo_relpath": cat}})
    def enqueue(*proposals):
        return app._auto_enqueue_acceptance_proposals("demo", list(proposals), now=10)

    first = {"severity": "P1", "title": "Lost update", "detail": "Preserve the latest value.",
             "files": ["./src/pkg/jobs/a.py", "../unsafe", "/outside", 23], "location": "src/pkg/jobs/b.py:7:8"}
    second = {"severity": "P1", "title": "Missing default", "detail": "Initialize the default.",
              "file": "src/pkg/jobs/c.py:17", "files": ["src/pkg/jobs/c.py"]}
    protected = {"severity": "P0", "title": "Catalog edit", "file": cat + ":12"}
    prose_only = {"severity": "P0", "title": f"Update `{cat}`."}
    tid, = enqueue(protected, prose_only, first, second)
    bucket = app.tasks.get("demo", tid)
    assert bucket.owned_paths == ("src/pkg/jobs/a.py", "src/pkg/jobs/b.py", "src/pkg/jobs/c.py")
    assert bucket.acceptance == (first["detail"], second["detail"])
    assert bucket.context["consolidation_bucket"] == "proposal:P1:src/pkg/jobs"
    assert [s["title"] for s in bucket.context["merged_sources"]] == [first["title"], second["title"]]
    assert enqueue(first, {**second, "title": "Fix missing default."}) == []

    third = {**second, "title": "Expired handle"}
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(enqueue, (third, third))) == [[], [tid]]
    assert len(app.tasks.get("demo", tid).context["merged_sources"]) == 3
    app.tasks.claim_task("demo", tid, owner_thread="worker", harness="human")
    new_id, = enqueue({**second, "title": "Handle leak"})
    assert new_id != tid
    mixed = {"severity": "P0", "title": f"Update {cat} and src/main.py together"}
    assert len(enqueue(mixed)) == 1


def test_proposals_can_disable_consolidation(tmp_path):
    app = _make_app(tmp_path, config={"review": {"post_land": {"consolidate_proposals": False}}})
    ids = app._auto_enqueue_acceptance_proposals("demo", [
        {"severity": "P1", "title": name, "files": ["src/lib/code.py"]} for name in ("One", "Two")
    ], now=12)
    assert len(ids) == 2
    for tid in ids:
        task = app.tasks.get("demo", tid)
        assert task.owned_paths == ("src/lib/code.py",)
        assert "consolidation_bucket" not in task.context


def split(app, tid, **overrides):
    resp = request(app, "POST", f"tasks/{tid}/decision", {
        "action": "accept_and_split_followup",
        "findings": [{"title": f"Finding {tid}", "file": f"src/pkg/jobs/{tid}.py", "line": 15}],
        **overrides,
    })
    return resp


def test_split_reuses_only_open_unclaimed_followups(tmp_path):
    app = _make_app(tmp_path)
    for tid in ("A", "B", "C", "D", "E"):
        app.tasks.add_task("demo", TaskSpec(tid, tid, labels=("post-gate",) if tid == "C" else ()))
    def followup(tid, **kwargs):
        response = split(app, tid, **kwargs)
        assert response.status == 200, response.body
        target = response.body["followup_task"]["task_id"]
        parent = app.tasks.get("demo", tid)
        assert parent.state == "done"
        assert parent.context["completion_summary"]["split_followup_task_id"] == target
        return target

    bucket = followup("A")
    assert followup("B") == bucket
    task = app.tasks.get("demo", bucket)
    assert task.owned_paths == ("src/pkg/jobs/A.py", "src/pkg/jobs/B.py")
    assert task.context["merged_sources"] == [{"source_task_id": "B", "findings_count": 1}]
    assert len(task.acceptance) == 2
    assert app.tasks.get("demo", followup("C")).context["consolidation_bucket"].startswith("followup:post:")
    assert "consolidation_bucket" not in app.tasks.get("demo", followup("D", no_consolidate=True)).context
    app.tasks.claim_task("demo", bucket, owner_thread="worker", harness="codex")
    assert followup("E") != bucket


def test_split_rollback_and_retry_never_double_append(tmp_path, monkeypatch):
    app = _make_app(tmp_path)
    for tid in ("A", "B"):
        app.tasks.add_task("demo", TaskSpec(tid, tid))
    target = split(app, "A").body["followup_task"]["task_id"]
    original = app.tasks.get("demo", target)
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise ConflictError("injected settlement conflict")
        patch.setattr(app.tasks, "complete_task", fail)
        assert split(app, "B").status == 409
    assert app.tasks.get("demo", target) == original
    assert app.tasks.get("demo", "B").context["pending_split_settlement"]
    assert split(app, "B").status == 200
    assert split(app, "B").status == 409
    assert sum("src/pkg/jobs/B.py" in t.owned_paths for t in app.tasks.list_tasks("demo")) == 1


def test_consolidate_cli_land_and_review_award_children(tmp_path, capsys, monkeypatch):
    bare, work, base = _init_bare_and_work(tmp_path)
    catalog = {"groups": [{"id": "G", "nodes": [
        {"id": node, "weight": 1, "earned": 0, "tasks": tasks, "outcome": f"Verify {node}"}
        for node, tasks in [("shared", ["A", "B"]), ("one", ["A"]), ("two", ["B"])]
    ]}]}
    relpath = "docs/catalog.json"
    base = _push_branch_commit(work, base, "main", {relpath: json.dumps(catalog)}, "define goals")
    config = _make_project(bare).config
    config["goal_catalog"] = {"repo_relpath": relpath, "require_explicit_catalog_accept": True}
    app = _make_app(tmp_path, config=config)
    for tid in ("A", "B", "unrelated"):
        app.tasks.add_task("demo", TaskSpec(tid, tid, owned_paths=(f"src/pkg/jobs/{tid}.py",)))
    app.tasks.add_task("demo", TaskSpec("downstream", "Depends on children", depends_on=("A", "B")))
    args = ("--tasks", "A,unrelated", "--tasks", "B")
    preview = cli(app, capsys, "task", "consolidate", *args, "--dry-run")
    assert preview["created_tasks"] == []
    assert preview["groups"][0]["member_task_ids"] == ["A", "B"]
    assert app.tasks.get("demo", "A").state == "ready"
    applied = cli(app, capsys, "task", "consolidate", *args)
    assert applied["groups"] == preview["groups"]
    umbrella = applied["created_tasks"][0]["task_id"]
    # Already accepted direct bindings must not let reconciliation close the umbrella before child review.
    catalog["groups"][0]["nodes"].append({
        "id": "prior", "tasks": [umbrella], "weight": 1, "earned": 1, "evidence": "previously verified",
    })
    base = _push_branch_commit(work, base, "main", {relpath: json.dumps(catalog)}, "bind umbrella")
    task = app.tasks.claim_task("demo", umbrella, owner_thread="worker", harness="codex")
    head = _push_branch_commit(work, base, "feature", {"src/pkg/jobs/A.py": "fixed\n"}, "repair")
    resp = request(app, "POST", "land", {"task_id": umbrella, "claim_token": task.claim_token,
                                         "commit_sha": head, "skip_ci_reason": "verified locally"})
    assert resp.status == 202, resp.body
    assert WorkerPool(app).run_once("worker", run_maintenance=False)
    assert app.tasks.get("demo", umbrella).state == "awaiting_acceptance"
    # Review the published squash, not the original topic checkout.
    _git(work, "fetch", "origin", "main")
    _git(work, "checkout", "--detach", "FETCH_HEAD")
    summary = app.tasks.get("demo", umbrella).context["completion_summary"]
    assert (summary["base_sha"], summary["commit_sha"]) == (base, _git(work, "rev-parse", "HEAD"))
    assert set(app._capture_review_snapshots("demo", [umbrella])[umbrella]["node_ids"]) == {"one", "two", "shared"}

    def review(profile, tids, prompt):
        assert all(f"Verify {node}" in prompt for node in ("one", "two", "shared"))
        return [result(tid) for tid in tids]
    calls = install_reviewer(monkeypatch, review)
    out = cli(app, capsys, "acceptance", "review-batch", "--tasks", umbrella, "--single-reviewer-lightweight",
              "--skip-commit-check", "--workdir", str(work))
    assert len(calls) == 2
    assert out["summary"]["settlements"][umbrella]["action"] == "accepted"
    catalog = load_project_goal_catalog(app.projects.get("demo").spec)
    assert all(n.accepted for n in catalog.all_nodes())
    for child in ("A", "B"):
        rec = app.tasks.get("demo", child)
        assert rec.state == "done" and rec.context["completed_via_consolidation"] == umbrella
    completed = app.tasks.get("demo", umbrella)
    assert completed.state == "done"
    assert completed.context["completion_summary"]["changed_files"] == ["src/pkg/jobs/A.py"]
    assert app.tasks.get("demo", "downstream").state == "ready"


def test_consolidate_gate_dependency_closure_and_limits(tmp_path):
    cfg = {"milestone_views": [{"id": "gate", "name": "Gate", "anchor_tasks": ["anchor"]}]}
    app = _make_app(tmp_path, config=cfg)
    for tid in ("A", "B", "other"):
        app.tasks.add_task("demo", TaskSpec(tid, tid, owned_paths=(f"src/pkg/jobs/{tid}",)))
    app.tasks.add_task("demo", TaskSpec("middle", "Intermediate", depends_on=("A", "B")))
    app.tasks.add_task("demo", TaskSpec("anchor", "Anchor", depends_on=("middle",)))
    body = {"task_ids": ["A", "B", "other"], "dry_run": True}
    def plan(**overrides):
        return request(app, "POST", "tasks/consolidate", {**body, **overrides}, prefix="/v1")
    groups = plan().body["groups"]
    assert len(groups) == 1 and groups[0]["is_gate"] and groups[0]["member_task_ids"] == ["A", "B"]
    assert plan(max_paths=1).body["groups"] == []
    assert plan(min_group_size=3).body["groups"] == []
    assert plan(dry_run="true").status == 400
    assert plan(task_ids="A,B").status == 400


def test_next_applies_configured_backpressure_and_query_override(tmp_path):
    app = _make_app(tmp_path, config={"review": {"post_land": {"max_awaiting_backpressure": 1, "urgent_priority_cutoff": 3}}})
    for tid, priority in [("waiting", 40), ("urgent", 3), ("ordinary", 4)]:
        app.tasks.add_task("demo", TaskSpec(tid, tid, priority=priority))
    def next_tasks(**query):
        resp = app.dispatch("GET", "/v1/projects/demo/tasks/next", query=query)
        return [t["task_id"] for t in resp.body["tasks"]]
    assert set(next_tasks()) == {"waiting", "urgent", "ordinary"}
    app.tasks.mark_awaiting_acceptance("demo", "waiting")
    assert next_tasks() == ["urgent"]
    assert next_tasks(max_awaiting_acceptance="2") == ["urgent", "ordinary"]


@pytest.mark.parametrize(("config", "limit"), [({}, 6), ({"tasks": {"consolidation_max_paths": 7}}, 7)])
def test_consolidation_path_limit_precedence_through_cli(tmp_path, capsys, config, limit):
    app = _make_app(tmp_path, config=config)
    for i in range(8):
        app.tasks.add_task("demo", TaskSpec(f"review-{i}", "Work", owned_paths=(f"src/pkg/jobs/{i}",)))
    def sizes(*args):
        plan = cli(app, capsys, "task", "consolidate", "--dry-run", *args)
        return [len(g["owned_paths"]) for g in plan["groups"]]
    assert sizes()[0] == limit
    assert sizes("--max-paths", "8") == [8]
    assert sizes("--max-paths", "6") == [6, 2]


def test_task_note_cli_file_and_http_preserve_live_contract(tmp_path, capsys):
    app = _make_app(tmp_path, config={"patrol": {"enabled": True}})
    app.tasks.add_task("demo", TaskSpec("A", "Work", description="Original contract"))
    claim = app.tasks.claim_task("demo", "A", owner_thread="worker", harness="codex")
    note = cli(app, capsys, "task", "note", "--id", "A", "--text", "First update")["note"]
    body = tmp_path / "worklog.txt"
    body.write_text("完成\n" * 200, encoding="utf-8")
    second = cli(app, capsys, "task", "note", "--id", "A", "--file", str(body), "--kind", "handoff")["note"]
    assert app.db.cas.get_text(second["cas_sha256"]) == body.read_text(encoding="utf-8")
    assert second["kind"] == "handoff" and note["kind"] == "note"
    third = request(app, "POST", "tasks/A/notes", {"text": "Final update", "actor": "impersonated"}, prefix="/v1")
    assert third.status == 201 and third.body["note"]["actor"] != "impersonated"
    assert request(app, "POST", "tasks/A/notes", {"text": "  "}).status == 400
    assert request(app, "POST", "tasks/missing/notes", {"text": "unknown task"}).status == 404
    assert request(app, "POST", "tasks", {"title": "Forged", "context": {"worklog": [note]}}).status == 400
    packet = request(app, "GET", "tasks/A").body
    assert packet["description"] == "Original contract"
    assert packet["task"]["context"]["worklog"] == [note, second, third.body["note"]]
    assert request(app, "GET", "tasks/A/spec-rev").body["spec_changed"] is False
    assert request(app, "POST", "patrol/run", {}).status == 200
    landed = request(app, "POST", "land", {"task_id": "A", "claim_token": claim.claim_token, "commit_sha": "a" * 40})
    assert landed.status == 202, landed.body


def _review_project(tmp_path, **options):
    bare, work, _ = _init_bare_and_work(tmp_path)
    spec = _make_project(bare, review_scope="all")
    spec.config["review"]["post_land"].update(options)
    app = ControlPlaneApp(StateDB(tmp_path / "review.db"))
    app.projects.register(spec)
    return app, work


def _settled_small_change(app, work, tid, path):
    _git(work, "fetch", "origin", "main")
    head = _push_branch_commit(work, "FETCH_HEAD", tid, {path: f"label = '{tid}'\n"}, "small change")
    app.tasks.add_task("demo", TaskSpec(tid, tid, owned_paths=(path,)))
    task = app.tasks.claim_task("demo", tid, owner_thread="worker", harness="human")
    response = request(app, "POST", "land", {"commit_sha": head, "task_id": tid, "claim_token": task.claim_token})
    assert response.status == 202, response.body
    assert WorkerPool(app).run_once("worker", run_maintenance=False)
    op = app.ops.get("demo", response.body["operation"]["operation_id"])
    assert op.state == "succeeded", op.error
    landed = app.tasks.get("demo", tid)
    assert landed.state == "awaiting_acceptance"
    assert landed.context["last_settled_operation_id"] == op.operation_id
    assert landed.context["completion_summary"]["changed_files"] == [path]
    _git(work, "fetch", "origin", "main")


def test_review_cli_escalating_reject_and_fallback_cohort(tmp_path, monkeypatch, capsys):
    app, work = _review_project(tmp_path, coalesce_fallback_pack=True)
    for tid in ("A", "B"):
        _settled_small_change(app, work, tid, f"{tid}/main.py")
    def review(profile, tids, prompt):
        return [result(tid, "reject", [FINDING]) if tid == "A" else result(tid) for tid in tids]
    calls = install_reviewer(monkeypatch, review)
    out = cli(app, capsys, "acceptance", "review-batch", "--tasks", "A,B", "--execution-mode", "escalating",
              "--precompute-diff-chars", "0", "--workdir", str(work), "--dry-run")
    assert calls == [("claude_opus_high", ["A", "B"]), ("gemini_neon_high", ["B"])]
    assert [(p["profile_id"], p["task_ids"]) for p in out["cohorts"]] == calls
    assert out["merged"]["results"]["A"]["verdict"] == "reject"
    assert app.tasks.get("demo", "A").state == "awaiting_acceptance"


def test_review_cli_lightweight_cooldown_across_batches(tmp_path, monkeypatch, capsys):
    app, work = _review_project(tmp_path, quota_cooldown_sec=600, enable_failover=False)
    store_dir = tmp_path / "checkpoints"
    store = ReviewerCooldownStore(store_dir)
    store.record_cooldown("expired", "quota_exhausted", now=1)
    def review(profile, tids, prompt):
        if profile.profile_id == "claude_opus_high":
            return {"ok": False, "error": "quota exhausted"}
        return [result(tid) for tid in tids]
    calls = install_reviewer(monkeypatch, review)
    def batch(tid):
        _settled_small_change(app, work, tid, "pkg/main.py")
        return cli(app, capsys, "acceptance", "review-batch", "--tasks", tid, "--single-reviewer-lightweight",
                   "--checkpoint-dir", str(store_dir), "--no-resume", "--workdir", str(work))
    first = batch("first")
    assert set(first["active_cooldowns"]) == {"claude_opus_high"}
    assert 0 < store.active_cooldowns()["claude_opus_high"]["remaining_sec"] <= 600
    assert "expired" not in json.loads(store.path.read_text())
    second = batch("second")
    assert second["routing"]["second"]["active_cooldowns"] == ["claude_opus_high"]
    assert calls == [("claude_opus_high", ["first"]), ("gemini_neon_high", ["second"])]
    assert app.tasks.get("demo", "second").state == "done"


def test_reviewer_run_preserves_safe_proposal_locations(tmp_path):
    app = _make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec("A", "Source"))
    app.tasks.mark_awaiting_acceptance("demo", "A")
    response = request(app, "POST", "acceptance/apply-verdicts", {"task_ids": ["A"], "reviewer_runs": [{
        "ok": True, "profile": {"id": "test"}, "payload": {
            "results": [result("A")],
            "out_of_scope_proposals": [{
                "severity": "P1", "source_task_id": "A", "title": "Missing cleanup",
                "files": ["/tmp/unsafe.py"], "location": "src/pkg/jobs/a.py (L1-L4)",
            }],
        },
    }]})
    assert response.status == 200, response.body
    tid, = response.body["summary"]["auto_enqueued_proposals"]
    assert app.tasks.get("demo", tid).owned_paths == ("src/pkg/jobs/a.py",)


@pytest.mark.parametrize("action", ["approve_accept", "accept_and_split_followup"])
def test_operator_decisions_award_active_children(tmp_path, action):
    bare, work, base = _init_bare_and_work(tmp_path)
    relpath = "docs/catalog.json"
    nodes = [{"id": tid, "tasks": [tid], "earned": 0, "weight": 1} for tid in ("A", "B", "C", "D")]
    data = {"groups": [{"id": "G", "nodes": nodes}]}
    _push_branch_commit(work, base, "main", {relpath: json.dumps(data)}, "catalog")
    app = _make_app(tmp_path, repo_path=bare, config={
        "goal_catalog": {"repo_relpath": relpath},
        "review": {"post_land": {"human_signoff_items": ["B"]}},
    })
    for tid in ("A", "B", "C", "D"):
        app.tasks.add_task("demo", TaskSpec(tid, tid, owned_paths=(f"pkg/core/{tid}.py",)))
    response = request(app, "POST", "tasks/consolidate", {"task_ids": ["A", "B", "C", "D"]})
    umbrella = response.body["created_tasks"][0]["task_id"]
    app.tasks.cancel_task("demo", "C")
    app.tasks.unblock_task("demo", "D", force_unconsolidate=True)
    app.tasks.mark_awaiting_acceptance("demo", umbrella)
    snaps = app._capture_review_snapshots("demo", [umbrella])
    assert set(snaps[umbrella]["node_ids"]) == {"A", "B"}
    if action == "approve_accept":
        reviewed = request(app, "POST", "acceptance/apply-verdicts", {
            "merged": {"results": {umbrella: {"verdict": "pass"}}}, "reviewed_snapshots": snaps,
        })
        assert reviewed.body["summary"]["settlements"][umbrella]["action"] == "awaiting_human_signoff"
    accepted = request(app, "POST", f"tasks/{umbrella}/decision", {"action": action, "note": "operator review"})
    assert accepted.status == 200, accepted.body
    assert accepted.body["task"]["state"] == "done"
    catalog = load_project_goal_catalog(app.projects.get("demo").spec)
    assert {n.node_id for n in catalog.all_nodes() if n.accepted} == {"A", "B"}
    assert [app.tasks.get("demo", t).state for t in ("A", "B", "C", "D")] == ["done", "done", "cancelled", "ready"]


def test_review_diff_override_and_explicit_reviewers(tmp_path, monkeypatch, capsys):
    _, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "feature", {"feature.py": "value = 42\n"}, "feature")
    app = _make_app(tmp_path, config={"review": {"post_land": {"lightweight_single_reviewer": True}}})
    app.tasks.add_task("demo", TaskSpec("A", "Work", owned_paths=("feature.py",)))
    app.tasks.mark_awaiting_acceptance("demo", "A", summary={"commit_sha": head})
    prompts = []
    def review(profile, tids, prompt):
        prompts.append(prompt)
        return [result(t) for t in tids]
    calls = install_reviewer(monkeypatch, review)
    out = cli(app, capsys, "acceptance", "review-batch", "--tasks", "A", "--reviewers", "gemini_neon_high,codex_astra_high",
              "--precompute-diff-chars", "80", "--dry-run", "--checkpoint-dir", str(tmp_path / "unused"),
              "--workdir", str(work))
    assert sorted(p for p, _ in calls) == ["codex_astra_high", "gemini_neon_high"]
    assert all("Bounded commit diff" in prompt and "[TRUNCATED]" in prompt for prompt in prompts)
    assert out["active_cooldowns"] == {} and not (tmp_path / "unused").exists()


def test_split_catalog_award_failure_leaves_existing_bucket_untouched(tmp_path, monkeypatch):
    config = {"goal_catalog": {"inline": {"groups": [{"id": "G", "nodes": [
        {"id": "goal", "tasks": ["B"], "weight": 1, "earned": 0},
    ]}]}}}
    app = _make_app(tmp_path, config=config)
    for tid in ("A", "B"):
        app.tasks.add_task("demo", TaskSpec(tid, tid))
    bucket = split(app, "A").body["followup_task"]["task_id"]
    before = app.tasks.get("demo", bucket)
    award_result = {"awarded": False, "reason": "conflict"}
    def award(*args, **kwargs):
        assert app.tasks.get("demo", bucket) == before
        assert kwargs["node_ids"] == ["goal"]
        return award_result
    monkeypatch.setattr("dcp.server.services.task_decisions.award_catalog_nodes_commit", award)
    assert split(app, "B").status == 409
    assert app.tasks.get("demo", bucket) == before
    assert not app.tasks.get("demo", "B").context.get("pending_split_settlement")
    award_result["awarded"] = True
    response = split(app, "B")
    assert response.status == 200 and response.body["followup_task"]["task_id"] == bucket
    assert app.tasks.get("demo", bucket).context["merged_sources"] == [{"source_task_id": "B", "findings_count": 1}]


def test_umbrella_waits_for_external_catalog_sibling(tmp_path):
    cfg = {"goal_catalog": {"inline": {"groups": [{"id": "G", "nodes": [
        {"id": "goal", "tasks": ["A", "B", "external"], "weight": 1, "earned": 0},
    ]}]}}}
    app = _make_app(tmp_path, config=cfg)
    for tid in ("A", "B", "external"):
        app.tasks.add_task("demo", TaskSpec(tid, tid, owned_paths=(f"pkg/core/{tid}",)))
    group = request(app, "POST", "tasks/consolidate", {"task_ids": ["A", "B"]})
    umbrella = group.body["created_tasks"][0]["task_id"]
    app.tasks.mark_awaiting_acceptance("demo", umbrella)
    resp = request(app, "POST", "acceptance/apply-verdicts", {
        "merged": {"results": {umbrella: {"verdict": "pass"}}},
        "reviewed_snapshots": app._capture_review_snapshots("demo", [umbrella]),
    })
    settlement = resp.body["summary"]["settlements"][umbrella]
    assert settlement["action"] == "passed_waiting_sibling_tasks"
    assert settlement["waiting_siblings"] == {"goal": ["external"]}
    assert app.tasks.get("demo", "A").state == "blocked"
