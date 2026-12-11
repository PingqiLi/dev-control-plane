"""Compound contracts exercised against real project manifests, SQLite and Git trees."""

from dataclasses import replace
from datetime import UTC, datetime
import hashlib
import json
import subprocess

import pytest

from dcp.core.db import StateDB
from dcp.core.errors import ConflictError, ValidationError
from dcp.core.projects import (
    COMPOUND_SUBFEATURES, ProjectRegistry, ProjectSpec, is_compound_enabled,
    is_compound_subfeature_enabled, resolve_compound_config, validate_compound_config,
)
from dcp.core.schema import sha256_json
from dcp.core.tasks import TaskBoard, TaskSpec
from dcp.pipeline import compound as c

DAY = 86400
NOW = datetime(2025, 2, 1, tzinfo=UTC).timestamp()
MARKDOWN = """---
id: solver
status: active
mechanism: 'Check the # key, then it''s safe.' # comment
check: "Read: verify"
applies_to_paths: # any listed scope
  - src/dcp/core/
  - 'pyproject.toml'
verified_at: 2025-01-30
evidence_tasks: [T-1, "id,2", 't#3', T-4] # comment
owner: reviewer
guard_test: tests/test_guard.py
code_anchors: ["pkg#symbol"]
---
Keep the invariant visible.
"""


def spec(**settings):
    return ProjectSpec.from_dict({"project": {"id": "demo"}, "compound": settings})


@pytest.fixture
def db(tmp_path):
    store = StateDB(tmp_path / "state.db")
    ProjectRegistry(store).register(spec())
    yield store
    store.close()


def add(db, tid, *, ctx=None, now=NOW, labels=(), title=None):
    return TaskBoard(db).add_task("demo", TaskSpec(tid, title or tid, labels=labels, context=ctx or {},
                                                  owned_paths=("src/dcp/core/db.py",)), now=now)


def event(db, tid, action, *, now=NOW, diff=None):
    return db.append_audit(project_id="demo", entity_type="task", entity_id=tid,
                           action=action, actor="test", diff=diff, now=now)


def card(**fields):
    parsed, errors = c.parse_compound_card_markdown(MARKDOWN, rel_path="docs/solutions/a.md")
    assert not errors
    return replace(parsed, **fields)


def test_compound_config_roundtrip():
    assert COMPOUND_SUBFEATURES == ("collect", "distill", "inject_author", "inject_review")
    cfg = resolve_compound_config(None)
    assert all(cfg[k] is False for k in ("enabled", *COMPOUND_SUBFEATURES))
    assert not is_compound_enabled({})
    assert cfg["solutions_dir"] == "docs/solutions" and cfg["fast_cooldown_seconds"] == 21600
    assert cfg["reviewer_profile"] is cfg["governance_labels"] is None
    assert cfg["test_conventions_path"] is None
    assert validate_compound_config({"test_conventions_path": None}) == {"test_conventions_path": None}
    raw = {"project": {"id": "demo"}, "compound": {"enabled": True, "collect": True, "fast_done_ratio": 1,
           "test_conventions_path": "./docs//quality/testing.md", "governance_labels": ["queue", "fix", "queue"]},
           "review": {"post_land": {"path_rubrics": ["untouched"]}}}
    project = ProjectSpec.from_dict(raw)
    assert ProjectSpec.from_dict(project.to_dict()) == project
    assert project.config["review"]["post_land"] == raw["review"]["post_land"]
    assert project.config["compound"]["governance_labels"] == ["queue", "fix"]
    assert project.config["compound"]["fast_done_ratio"] == 1.0
    assert project.config["compound"]["test_conventions_path"] == "docs/quality/testing.md"
    assert is_compound_enabled(project.config)
    assert is_compound_subfeature_enabled(project.config, "collect")
    assert not is_compound_subfeature_enabled(project.config, "distill")
    assert not is_compound_subfeature_enabled(spec(collect=True).config, "collect")
    with pytest.raises(ValidationError):
        is_compound_subfeature_enabled(None, "unknown")


@pytest.mark.parametrize("raw", [
    [], None, {"unknown": 1}, {"enabled": "false"}, {"collect": 1}, {"inject_author": None},
    {"fast_done_ratio": True}, {"fast_done_ratio": float("nan")}, {"fast_done_ratio": float("inf")},
    {"fast_done_ratio": 0.049}, {"max_injected_cards": True}, {"max_injected_bytes": 119},
    {"max_injected_cards": 3}, {"max_open_governance_tasks": -1}, {"holdout_pct": 51},
    {"solutions_dir": "src/../a"}, {"solutions_dir": "/root"}, {"solutions_dir": "a\\b"},
    {"solutions_dir": "x\0y"}, {"solutions_dir": "a" * 161}, {"reviewer_profile": "a b"},
    *({"test_conventions_path": path} for path in ("/abs", "../escape", "a\\b", "a\u200bb", "", "a" * 161)),
    {"governance_labels": "text"}, {"governance_labels": [1]}, {"governance_labels": ["bad label"]},
    {"governance_labels": ["a"] * 9}, {"slow_max_interval_seconds": 86400},
    {"slow_min_interval_seconds": 900000},
])
def test_invalid_config(raw):
    with pytest.raises(ValidationError):
        validate_compound_config(raw)


def test_incremental_audit_cursor(db):
    ids = [event(db, "case", "review") for _ in range(7)]
    assert [e["audit_id"] for e in db.list_audit("demo", after_seq=None, limit=4)] == ids[-4:][::-1]
    assert db.list_audit("demo", limit=-1)[0]["audit_id"] == ids[-1]
    collected = []
    while page := db.list_audit("demo", entity_type="task", action="review", entity_id="case",
                                after_seq=collected[-1] if collected else 0, limit=2):
        collected.extend(e["audit_id"] for e in page)
    assert collected == ids


@pytest.mark.parametrize("path", ["", ".", "./", "*", "**", "src", "src/", "./src", "tests", "docs", "scripts",
                                  "/a/b", "../a", "a/../b", "a/b\\c", "a/?.txt", "a/[x].md", "x\0.md"])
def test_broad_or_unsafe_path(path):
    assert not c.is_narrow_compound_path(path)
    raw = MARKDOWN.replace("  - src/dcp/core/", f"  - '{path}'")
    parsed, errors = c.parse_compound_card_markdown(raw, rel_path="bad.md")
    assert parsed is None and errors


@pytest.mark.parametrize(("old", "new"), [
    ("2025-01-30", "2025-02-30"), ("status: active", "status: retired"), ("check: \"Read: verify\"", "check: ''"),
    ("id: solver", "id: [solver]"), ("owner: reviewer", "owner: [reviewer]"),
    ("guard_test: tests/test_guard.py", "expires_at: yesterday"), ("id: solver", "id: solver\nid: other"),
    ("code_anchors: [\"pkg#symbol\"]", "code_anchors: symbol"),
    ("id: solver", "id: solver\nsuperseded_by: [target]"), ("evidence_tasks: [T-1,", "evidence_tasks: [[T-1],"),
    ("mechanism: 'Check the # key, then it''s safe.'", "mechanism: " + "x" * 301),
    ("check: \"Read: verify\"", "check: " + "x" * 401),
])
def test_bad_frontmatter(old, new):
    parsed, errors = c.parse_compound_card_markdown(MARKDOWN.replace(old, new), rel_path="bad.md")
    assert parsed is None and errors


def write_bare_card(repo, markdown):
    # Build a real HEAD tree directly, without needing a checked-out branch.
    def git(*args, stdin=None):
        return subprocess.run(["git", "-C", str(repo), *args], text=True, input=stdin, capture_output=True,
                              check=True, timeout=5).stdout.strip()
    blob = git("hash-object", "-w", "--stdin", stdin=markdown)
    solutions = git("mktree", stdin=f"100644 blob {blob}\ta.md\n")
    docs = git("mktree", stdin=f"040000 tree {solutions}\tsolutions\n")
    tree = git("mktree", stdin=f"040000 tree {docs}\tdocs\n")
    commit = git("-c", "user.name=Tests", "-c", "user.email=fixture@example.org", "commit-tree", tree, "-m", "cards")
    git("update-ref", "HEAD", commit)
    return solutions


def test_card_sources_cache_invalidation_and_io_failures(tmp_path, monkeypatch):
    work = tmp_path / "work"
    directory = work / "docs/solutions/nested"
    directory.mkdir(parents=True)
    (directory / "a.md").write_text(MARKDOWN)
    (directory / "bad.md").write_text("---\nid: missing delimiter\n")
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    oid = write_bare_card(bare, MARKDOWN)
    c.clear_compound_card_cache()
    project = replace(spec(), config={"verify": {"repo_path": str(work)}, "goal_catalog": {"repo_path": str(bare)}})
    local = c.load_compound_cards(project)
    assert not local["error"] and len(local["invalid_cards"]) == 1
    local_card, = local["cards"]
    assert local_card.rel_path == "docs/solutions/nested/a.md"
    assert local_card.mechanism == "Check the # key, then it's safe."
    assert local_card.evidence_tasks == ("T-1", "id,2", "t#3", "T-4")
    assert local_card.code_anchors == ("pkg#symbol",) and local_card.summary.startswith("Keep")
    assert json.loads(json.dumps(local_card.to_dict()))["applies_to_paths"] == ["src/dcp/core/", "pyproject.toml"]
    remote = c.load_compound_cards(project, repo_dir=bare)
    assert remote["tree_oid"] == oid and remote["cards"][0].rel_path == "docs/solutions/a.md"
    with monkeypatch.context() as m:
        m.setattr(c.cards, "parse_compound_card_markdown", lambda *a, **kw: pytest.fail("cached card reparsed"))
        assert c.load_compound_cards(project) == local
        assert c.load_compound_cards(project, repo_dir=bare) == remote
    changed = MARKDOWN.replace("id: solver", "id: new-solver\ngeneration: 2\nexpires_at: null")
    (directory / "a.md").write_text(changed)
    assert c.load_compound_cards(project)["cards"][0].card_id == "new-solver"
    assert write_bare_card(bare, changed) != oid
    fallback = replace(project, config={"goal_catalog": {"repo_path": str(bare)}})
    assert c.load_compound_cards(fallback)["cards"][0].card_id == "new-solver"
    for missing in (None, tmp_path, tmp_path / "absent"):
        result = c.load_compound_cards(spec(), repo_dir=missing)
        assert result["tree_oid"] is None and result["error"]
        assert result["cards"] == result["invalid_cards"] == []


def test_card_ranking_expiry_dedupe_and_budget():
    a = card()
    cards = [replace(a, card_id=k, status=k) for k in ("draft", "mechanized", "superseded")]
    cards += [replace(a, card_id="old", verified_at="2024-01-01"), replace(a, card_id="expired", expires_at="2025-02-01")]
    exact = replace(a, card_id="exact", applies_to_paths=("src/dcp/core/db.py",), verified_at="2025-01-20")
    match = c.match_compound_cards_for_task
    owned = ["./src/dcp/core/db.py"]
    settings = spec(max_injected_cards=2).config
    result = match([*cards, a, exact], owned, config=settings, now=NOW)
    assert result["matched_card_ids"] == ["exact", "solver"]
    lesson = result["lessons"][1]
    assert lesson["guard_test"] == a.guard_test and lesson["evidence_tasks"] == list(a.evidence_tasks[:3])
    first_size = len(json.dumps(result["lessons"][:1], ensure_ascii=False, separators=(",", ":")).encode())
    assert match([a, exact], owned, config=spec(max_injected_bytes=first_size, max_injected_cards=2).config,
                 now=NOW)["matched_card_ids"] == ["exact"]
    assert match([a], ["src/dcp/core_v2/db.py"], now=NOW)["lessons"] == []
    assert match([exact], ["src/dcp/core/"], now=NOW)["matched_card_ids"] == ["exact"]
    assert match([a, exact], owned, matched_rubrics=["EXACT"], open_findings=[{"id": "SOLVER"}], now=NOW)["lessons"] == []
    assert not match([a], owned, open_findings=[a.mechanism.upper()], now=NOW)["lessons"]
    assert match([a], [], now=NOW)["omitted_reason"] == "no_owned_paths"
    assert match([a], owned, config=spec(max_injected_cards=0).config, now=NOW)["omitted_reason"] == "max_injected_cards_zero"
    assert match([a], owned, task_state="done", now=NOW)["omitted_reason"] == "terminal_task"
    text = replace(a, mechanism="机制😀" * 80, check="检查" * 180, rel_path="a.md")
    for byte_cap in (120, 257, 799):
        result = match([text], owned, config=spec(max_injected_bytes=byte_cap).config, now=NOW)
        lesson, = result["lessons"]
        assert lesson["check"].endswith("...") and lesson["mechanism"].endswith("...")
        assert "guard_test" not in lesson and "evidence_tasks" not in lesson
        assert result["total_bytes"] == len(json.dumps([lesson], ensure_ascii=False, separators=(",", ":")).encode()) <= byte_cap


def test_projection_disabled_and_family_holdout(db, monkeypatch):
    task = add(db, "child", ctx={"split_from_task_id": "root"})
    with monkeypatch.context() as m:
        m.setattr(c.cards, "load_compound_cards", lambda *a, **kw: pytest.fail("disabled projection touched storage"))
        for project in (spec(enabled=True), spec(inject_author=True)):
            assert c.project_task_compound_lessons(project, task) == []
    a = card()
    monkeypatch.setattr(c.cards, "load_compound_cards", lambda *a_, **kw: {"cards": [a]})
    project = spec(enabled=True, inject_author=True, holdout_pct=50)
    decisions = set()
    for root in ("r1", "r2", "r3", "r4", "r5", "r6"):
        held = int.from_bytes(hashlib.sha256(root.encode()).digest()[:4], "big") % 100 < 50
        decisions.add(held)
        for child in ("child", "other"):
            sibling = replace(task, task_id=child, context={"parent_task_id": root})
            lessons = c.project_task_compound_lessons(project, sibling, now=NOW)
            assert bool(lessons) != held
            matched = c.match_compound_cards_for_task([a], sibling.owned_paths, config=project.config, task_id=child,
                                                      root_task_id=root, now=NOW)
            assert matched["holdout"] == held
    assert decisions == {True, False}


@pytest.mark.parametrize(("volume", "threshold"), [(12, 4), (36, 11), (50, 12)])
def test_velocity_and_done_baselines(db, volume, threshold):
    for n in range(volume):
        add(db, f"T-{n + 1}", ctx={"author_model": "model"})
    add(db, "old", now=NOW - 15 * DAY)
    add(db, "governance", labels=("compound:governance",))
    with db.write() as conn:
        conn.execute("UPDATE tasks SET state='done'")
    project = spec(enabled=True, collect=True, distill=True)
    result = c.collect_compound_signals(db, project, now=NOW)
    assert result["velocity"] == {"done_14d": volume, "active_days_14d": 1, "done_per_active_day_14d": volume,
                                  "dynamic_fast_done_threshold": threshold}
    _, state = c.load_compound_state(db, "demo")
    assert state["kpis"]["by_author_model"]["model"]["done_14d"] == volume
    assert state["kpis"]["by_domain"]["T"]["done_14d"] == volume
    digest = c.build_compound_distill_dossier(db, project, mode="slow", now=NOW)["dossier_sha256"]
    c.record_compound_distill_run(db, project, report("slow"), dossier_sha256=digest, now=NOW)
    c.collect_compound_signals(db, project, now=NOW + 1)
    _, state = c.load_compound_state(db, "demo")
    assert state["done_task_ids_since_slow"] == state["done_task_ids_since_fast"] == []


def test_cursor_page_cap_then_resume(db):
    project = spec(enabled=True, collect=True)
    with db.write() as conn:
        conn.executemany("INSERT INTO audit_log(project_id, entity_type, entity_id, action, actor, created_at) "
                         "VALUES ('demo', 'task', 'example', 'observe', 'test', ?)", ((NOW,) for _ in range(5002)))
    first = c.collect_compound_signals(db, project, now=NOW)
    assert first["new_audit_events"] == 5000
    assert first["coverage_gaps"] == [{"kind": "page_cap_reached", "after_seq": first["cursor_audit_seq"], "at": NOW}]
    second = c.collect_compound_signals(db, project, now=NOW)
    assert second["new_audit_events"] == 2 and second["cursor_audit_seq"] == first["cursor_audit_seq"] + 2
    assert c.collect_compound_signals(db, project, now=NOW)["new_audit_events"] == 0


def test_dual_loop_boundaries():
    state = {"first_seen_at": NOW - DAY, "pending_evidence": {
        root: {"has_rejection": True, "first_seen_at": NOW, "last_seen_at": NOW} for root in ("a", "b")
    }}
    def triggers(offset=0):
        return c.evaluate_compound_triggers(state, None, now=NOW + offset)
    assert triggers(1799)["fast"]["blocked_reasons"] == ["coalescing"]
    assert triggers(1800)["recommended_mode"] == "fast"
    state["last_fast_run_at"] = NOW
    assert triggers(21599)["fast"]["blocked_reasons"] == ["cooldown"]
    assert triggers(21600)["fast"]["due"]
    state["fast_run_timestamps"] = [NOW - 1, NOW]
    assert triggers(21600)["fast"]["blocked_reasons"] == ["daily_budget_exhausted"]
    assert not triggers(DAY + 1)["fast"]["condition_met"]
    state["done_task_ids_since_fast"] = ["1", "2", "3", "4"]
    assert triggers(DAY + 1)["fast"]["due"]
    state["done_task_ids_since_slow"] = list(range(50))
    assert triggers(1800)["recommended_mode"] == "slow"
    state["last_slow_run_at"] = NOW
    assert not triggers(2 * DAY - 1)["slow"]["volume_due"]
    assert triggers(2 * DAY)["slow"]["volume_due"]
    state.update(pending_evidence={}, done_task_ids_since_slow=[], done_task_ids_since_fast=[])
    for status in ("active", "expired"):
        state["card_health"] = {status: 1}
        assert not triggers(7 * DAY - 1)["slow"]["due"]
        assert triggers(7 * DAY)["recommended_mode"] == "slow"
    state["card_health"] = {}
    assert not triggers(8 * DAY)["due"]


def report(mode="fast", refs=None):
    proposals = [] if refs is None else [{
        "kind": "guard_test", "title": "Enforce invariant",
        "plain_summary": "Prevent invalid inputs from silently passing validation.",
        "target_paths": ["src/pkg/"],
        "mechanism": "check input", "check": "exercise both branches", "evidence_tasks": refs,
        "rationale": "regression",
    }]
    return {"mode": mode, "summary": "reviewed cases", "proposals": proposals, "retire_candidates": []}


def test_report_schema_types_and_item_limits():
    valid = report(refs=["T-1"])
    retire = {"card_id": "guide", "recommended_status": "mechanized", "reason": "now covered"}
    valid.update(retire_candidates=[retire], no_action_reason=None, dossier_sha256=None)
    assert c.validate_compound_distill_report(valid) == valid
    p = valid["proposals"][0]
    for invalid in (
        None, {}, {**valid, "extra": 7}, {**valid, "retire_candidates": [retire] * 21},
        {**valid, "proposals": [p] * 9}, {**valid, "mode": "auto"}, {**valid, "summary": False},
        {**valid, "retire_candidates": [{**retire, "recommended_status": "active"}]},
        {**valid, "retire_candidates": [{**retire, "bad": "key"}]}, {**valid, "no_action_reason": 1},
        *({**valid, "proposals": [{**p, **bad}]} for bad in [
            {"target_paths": ["src/"]}, {"kind": "other"}, {"evidence_tasks": [3]}, {"target_paths": "src/pkg/"},
            {"title": None}, {"card_id": False}, {"bad": "key"},
        ]),
    ):
        with pytest.raises(ValidationError):
            c.validate_compound_distill_report(invalid)


def test_collect_distill_and_status(db, tmp_path):
    project = spec(enabled=True, collect=True, distill=True, max_cases_per_batch=2)
    add(db, "root", title="a" * 300)
    add(db, "middle", ctx={"split_from_task_id": "root"})
    add(db, "child", ctx={"parent_task_id": "middle", "review_feedback": {"verdict": "reject"}})
    add(db, "independent", ctx={"review_reject_count": 1, "author_model": "model"})
    add(db, "manual", ctx={"decision_history": ["private decision body"]})
    add(db, "feedback-task", ctx={"compound_governance": True, "review_reject_count": 1})
    add(db, "labeled-task", labels=("compound:governance",))
    add(db, "completed")
    with db.write() as conn:
        conn.execute("UPDATE tasks SET owner_thread='private owner', claim_token='private token' WHERE task_id='root'")
        conn.execute("UPDATE tasks SET state='done' WHERE task_id='completed'")
    event(db, "root", "review", diff={"verdict": "changes_requested", "log": "private audit log"})
    event(db, "labeled-task", "review_rejected")
    event(db, "independent", "task.escalate")
    event(db, "middle", "task.requeue", now=NOW + 1, diff={"state": {"before": "claimed"}})
    directory = tmp_path / "docs/solutions"
    directory.mkdir(parents=True)
    (directory / "a.md").write_text(MARKDOWN)
    (directory / "b.md").write_text(MARKDOWN.replace("id: solver", "id: old").replace("2025-01-30", "2024-01-30"))
    (directory / "bad.md").write_text("invalid card")
    with pytest.raises(ConflictError, match="disabled"):
        c.collect_compound_signals(db, spec(collect=True))
    with pytest.raises(ValidationError):
        c.build_compound_distill_dossier(db, project, mode="invalid")
    collected = c.collect_compound_signals(db, project, repo_dir=tmp_path, now=NOW)
    assert collected["card_health"] == {"total": 2, "active": 2, "expired": 1, "mechanized": 0, "superseded": 0,
                                        "draft": 0, "invalid": 1, "expired_card_ids": ["old"], "error": None,
                                        "broken_anchor_count": 2, "invalid_cards": [
                                            {"path": "docs/solutions/bad.md", "errors": ["missing opening frontmatter delimiter"]}
                                        ]}
    _, state = c.load_compound_state(db, "demo")
    families = state["pending_evidence"]
    assert set(families) == {"root", "independent", "manual"}
    assert set(families["root"]["task_ids"]) == {"root", "child", "middle"}
    assert set(families["root"]["signals"]) == {"review_rejected", "rework"}
    assert families["independent"]["has_decision"] and families["manual"]["has_decision"]
    assert collected["triggers"]["fast"]["rejected_families_24h"] == 2
    assert c.collect_compound_signals(db, project, repo_dir=tmp_path, now=NOW + 1800)["new_audit_events"] == 0
    dossier = c.build_compound_distill_dossier(db, project, repo_dir=tmp_path, now=NOW + 1800)
    assert dossier["mode"] == "slow" and len(dossier["cases"]) == 2
    assert {c["expired"] for c in dossier["active_cards"]} == {True, False}
    assert all(len(case["summary"]) <= 300 for case in dossier["cases"])
    serialized = json.dumps(dossier)
    for private in ("claim_token", "owner_thread", "private owner", "private token", "private decision", "private audit"):
        assert private not in serialized
    digest = dossier.pop("dossier_sha256")
    dossier.pop("triggers")
    assert digest == sha256_json(dossier)
    fast = report(refs=["child"])
    with pytest.raises(ConflictError, match="disabled"):
        c.record_compound_distill_run(db, spec(enabled=True), fast)
    with pytest.raises(ValidationError):
        c.record_compound_distill_run(db, project, {})
    digest = c.build_compound_distill_dossier(db, project, mode="fast", now=NOW)["dossier_sha256"]
    receipt = c.record_compound_distill_run(db, project, fast, dossier_sha256=digest, now=NOW + 1800)
    assert receipt["governance_budget_remaining"] == 0 and receipt["open_governance_tasks"] == 2
    assert receipt["dossier_sha256"] == digest and receipt["proposals_count"] == 1
    assert db.list_audit("demo", action="distill_recorded")[0]["entity_id"] == receipt["run_id"]
    view = c.build_compound_status_view(db, project, repo_dir=tmp_path, now=NOW + 1801)
    assert json.loads(json.dumps(view))["pending_proposals"][0]["governance_budget_available"] is False
    assert view["recent_runs"][0]["run_id"] == receipt["run_id"] and view["last_fast_run_at"] == NOW + 1800
    assert view["effective"]["collect"] and not view["effective"]["inject_review"]
    assert view["kpis"]["by_author_model"]["model"]["rejected_tasks_14d"] == 1
    c.collect_compound_signals(db, project, now=NOW + 1900)
    _, state = c.load_compound_state(db, "demo")
    assert set(state["pending_evidence"]) == {"independent", "manual"}
    assert state["done_task_ids_since_fast"] == [] and state["done_task_ids_since_slow"] == ["completed"]
    digest = c.build_compound_distill_dossier(db, project, mode="slow", now=NOW + 2000)["dossier_sha256"]
    c.record_compound_distill_run(db, project, report("slow"), dossier_sha256=digest, now=NOW + 2000)
    c.collect_compound_signals(db, project, now=NOW + 2100)
    _, state = c.load_compound_state(db, "demo")
    assert not state["pending_evidence"] and not state["done_task_ids_since_slow"]
    cases = c.build_compound_distill_dossier(db, project, mode="slow", repo_dir=tmp_path, now=NOW + 2100)["cases"]
    assert cases[0]["task_ids"] == ["completed"]


def test_record_rollback_on_audit_failure(db, monkeypatch):
    def fail(**kwargs):
        raise RuntimeError("audit unavailable")
    monkeypatch.setattr(db, "append_audit", fail)
    with pytest.raises(RuntimeError, match="unavailable"):
        c.record_compound_distill_run(db, spec(enabled=True, distill=True), report(), now=NOW)
    version, state = c.load_compound_state(db, "demo")
    assert version == 0 and state["recent_runs"] == []


def test_regrouping_governance_cycle_and_review_time(db):
    project = spec(enabled=True, collect=True)
    add(db, "case-a", ctx={"parent_task_id": "case-b", "decision_history": ["approved"]})
    add(db, "case-b", ctx={"parent_task_id": "case-a", "review_reject_count": 1,
                          "first_reject_at": NOW - 15 * DAY})
    c.collect_compound_signals(db, project, now=NOW)
    _, state = c.load_compound_state(db, "demo")
    family = state["pending_evidence"]["case-a"]
    assert family["task_ids"] == ["case-a", "case-b"]
    assert family["has_rejection"] and family["has_decision"]
    assert state["kpis"]["by_domain"] == {}
    TaskBoard(db).update_task_context("demo", "case-b", {"compound_governance": True}, now=NOW + 1)
    c.collect_compound_signals(db, project, now=NOW + 2)
    _, state = c.load_compound_state(db, "demo")
    family = state["pending_evidence"]["case-a"]
    assert family["task_ids"] == ["case-a"]
    assert family["has_decision"] and not family["has_rejection"]


def test_ranking_prefers_exact_scope_then_specificity_then_utc_time():
    a = card()
    cards = [
        replace(a, card_id="general", applies_to_paths=("src/dcp/",)),
        replace(a, card_id="recent", verified_at="2025-01-30T11:00:00-01:00"),
        replace(a, card_id="older", verified_at="2025-01-30T13:00:00+02:00"),
    ]
    result = c.match_compound_cards_for_task(cards, ["src/dcp/core/file.py"], now=NOW)
    assert result["matched_card_ids"] == ["recent"]
    exact = replace(a, card_id="exact", applies_to_paths=("src/dcp/core",), verified_at="2025-01-20")
    result = c.match_compound_cards_for_task([*cards, exact], ["./src/dcp/core"], now=NOW)
    assert result["matched_card_ids"] == ["exact"]
    too_large = replace(a, card_id="x" * 300)
    result = c.match_compound_cards_for_task([too_large], ["pyproject.toml"], config=spec(max_injected_bytes=120).config,
                                             now=NOW)
    assert result["omitted_reason"] == "byte_budget" and result["lessons"] == []


def test_fast_run_cooldown_budget_and_bounded_history(db):
    project = spec(enabled=True, collect=True, distill=True, fast_coalesce_seconds=0)
    for tid in ("a", "b", "c"):
        add(db, tid, ctx={"review_reject_count": 1})
    c.collect_compound_signals(db, project, now=NOW)
    r = report(refs=["c"])
    r["proposals"] *= 2
    for i in range(13):
        digest = c.build_compound_distill_dossier(db, project, mode="fast", now=NOW + i)["dossier_sha256"]
        receipt = c.record_compound_distill_run(db, project, r if i == 0 else report(), dossier_sha256=digest, now=NOW + i)
    _, state = c.load_compound_state(db, "demo")
    assert state["recent_runs"][-1]["run_id"] == receipt["run_id"]
    assert len(state["recent_runs"]) == 12 and len(state["pending_proposals"]) == 1
    assert state["pending_proposals"][-1]["governance_budget_available"] is True
    assert set(state["pending_evidence"]) == {"a", "b"}
    fast = c.evaluate_compound_triggers(state, project.config, now=NOW + 15)["fast"]
    assert fast["blocked_reasons"] == ["cooldown", "daily_budget_exhausted"]
    c.record_compound_distill_run(db, project, report(), now=NOW + DAY + 15)
    _, state = c.load_compound_state(db, "demo")
    assert state["fast_run_timestamps"] == [NOW + DAY + 15]


def test_dossier_projects_only_summary_and_configured_fields(db):
    project = spec(enabled=True, collect=True)
    review = {"verdict": "reject", "summaries": ["review " * 100], "owner_thread": "secret"}
    add(db, "long-review", ctx={"review_feedback": review})
    c.collect_compound_signals(db, project, now=NOW)
    version, state = c.load_compound_state(db, "demo")
    state["velocity"]["claim_token"] = "secret"
    state["coverage_gaps"].append({"kind": "page_cap_reached", "at": NOW, "after_seq": 8, "lease": "secret"})
    db.kv_cas_put("demo", c.COMPOUND_KV_NAMESPACE, c.COMPOUND_KV_KEY, state, expected_version=version, now=NOW)
    dossier = c.build_compound_distill_dossier(db, project, now=NOW)
    assert dossier["cases"][0]["summary"] == ("review " * 100)[:300]
    assert dossier["cases"][0]["owned_paths"] == ["src/dcp/core/db.py"]
    assert "secret" not in json.dumps(dossier)


def test_first_collection_after_run_only_counts_new_completions(db):
    project = spec(enabled=True, collect=True, distill=True)
    add(db, "before", now=NOW - 1)
    digest = c.build_compound_distill_dossier(db, project, mode="slow", now=NOW)["dossier_sha256"]
    c.record_compound_distill_run(db, project, report("slow"), dossier_sha256=digest, now=NOW)
    add(db, "after", now=NOW + 1)
    with db.write() as conn:
        conn.execute("UPDATE tasks SET state='done'")
    c.collect_compound_signals(db, project, now=NOW + 2)
    _, state = c.load_compound_state(db, "demo")
    assert state["done_task_ids_since_slow"] == state["done_task_ids_since_fast"] == ["after"]


def test_distill_schema_satisfies_openai_strict_structured_output_rules():
    def _walk(node):
        assert "maxItems" not in node and "pattern" not in node
        if node.get("type") == "object":
            assert node.get("additionalProperties") is False
            assert set(node.get("required") or ()) == set((node.get("properties") or {}).keys())
            for child in (node.get("properties") or {}).values():
                _walk(child)
        elif node.get("type") == "array":
            _walk(node["items"])

    _walk(c.COMPOUND_DISTILL_SCHEMA)
    # Null optional fields (as emitted by OpenAI/Codex strict outputs) must validate cleanly.
    strict_payload = {
        "mode": "fast", "summary": "ok", "no_action_reason": None, "dossier_sha256": None,
        "proposals": [{
            "kind": "solution_card", "title": "t", "plain_summary": "Keep database invariants intact.",
            "target_paths": ["src/dcp/core/db.py"],
            "mechanism": "m", "check": "c", "evidence_tasks": ["T-1"], "rationale": "r", "card_id": None,
        }],
        "retire_candidates": [{
            "card_id": "old", "recommended_status": "mechanized", "reason": "done", "superseded_by": None,
        }],
    }
    assert c.validate_compound_distill_report(strict_payload) == strict_payload
