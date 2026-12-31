"""Compound v2 contracts across repository snapshots, task receipts and governance."""
from dataclasses import replace
from datetime import UTC, datetime
import json
from pathlib import Path
import subprocess

import pytest

from dcp.core.db import StateDB
from dcp.core.errors import ConflictError, NotFoundError, ValidationError
from dcp.core.projects import ProjectRegistry, ProjectSpec, resolve_compound_config, validate_compound_config
from dcp.core.schema import sha256_json
from dcp.core.tasks import TaskBoard, TaskSpec
from dcp.pipeline import compound as c
from dcp.server import ControlPlaneApp
from dcp.server.routers.compound import attach_author_compound_lessons

NOW = 1738368000  # 2025-02-01 UTC
DAY = 86400
LIMITS = {
    "governance_priority": (80, 10, 500), "max_overflow_pointers": (3, 0, 6),
    "max_overflow_bytes": (350, 100, 800), "slow_max_active_cards": (20, 5, 100),
    "slow_max_cards_per_dir": (3, 2, 20), "slow_pending_proposals_threshold": (6, 2, 30),
    "slow_expired_cards_threshold": (2, 1, 20),
}


def project(repo=None, **settings):
    return ProjectSpec.from_dict({
        "project": {"id": "demo"},
        **({"verify": {"repo_path": str(repo), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]}} if repo else {}),
        "compound": {"enabled": True, "collect": True, "distill": True, **settings},
    })


@pytest.fixture
def db(tmp_path):
    store = StateDB(tmp_path / "state.sqlite")
    ProjectRegistry(store).register(project())
    yield store
    store.close()


def card(cid, path="src/module.py", **fields):
    base = c.CompoundCard(cid, f"docs/solutions/{cid}.md", "active", "Mechanism", "Check",
                          (path,), "2025-01-15", guard_test="./tests/test_guard.py")
    return replace(base, **fields)


def write_card(root, cid, verified="2025-01-15", *, anchors=()):
    path = root / f"docs/solutions/{cid}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nid: {cid}\nstatus: active\nmechanism: Check bounds\ncheck: Run tests\n"
                    f"applies_to_paths: [src/module.py]\ncode_anchors: {json.dumps(anchors)}\nverified_at: {verified}\n---\n")
    return path


def proposal(kind, title=None):
    return {"kind": kind, "title": title or kind,
            "plain_summary": "Prevent recurring regressions on this module.",
            "mechanism": "Check inputs", "check": "Run both cases",
            "target_paths": ["src/module.py"], "evidence_tasks": ["T-1"], "rationale": "Observed rejection"}


MERGE = {"source_card_ids": ["left", "right"], "target_card_id": "merged", "target_path": "docs/solutions/merged.md",
         "mechanism": "Shared input", "check": "Check both cases", "reason": "Duplicate checks"}
RETIRE = {"card_id": "older", "recommended_status": "superseded", "reason": "Replaced"}
RENEW = {"card_id": "keep", "reason": "Still applies"}


def report(*proposals, **fields):
    return {"mode": "slow", "summary": "Review", "proposals": list(proposals), "retire_candidates": [], **fields}


def submit_report(db, spec, raw, *, now, **kwargs):
    dossier = c.build_compound_distill_dossier(db, spec, mode=raw["mode"], now=now)
    return c.record_compound_distill_run(db, spec, raw, dossier_sha256=dossier["dossier_sha256"], now=now, **kwargs)


@pytest.fixture
def governance_db(db):
    TaskBoard(db).add_task("demo", TaskSpec("T-1", "Source of regression"), now=NOW - DAY)
    with db.write() as conn:
        conn.execute("UPDATE tasks SET state='done' WHERE task_id='T-1'")
    return db


def governance_tasks(db):
    return [task for task in TaskBoard(db).list_tasks("demo") if task.context.get("compound_governance")]


def state(db):
    return c.load_compound_state(db, "demo")[1]


@pytest.mark.parametrize("key,bounds", LIMITS.items())
def test_bounded_settings(key, bounds):
    default, low, high = bounds
    assert resolve_compound_config({})[key] == default
    for v in (low, high):
        assert validate_compound_config({key: v}) == {key: v}
    for v in (low - 1, high + 1, True, float(low), str(low), None):
        with pytest.raises(ValidationError):
            validate_compound_config({key: v})


def test_opt_in_and_labels():
    defaults = resolve_compound_config(None)
    assert defaults["auto_create_governance_tasks"] is False and defaults["governance_docs_labels"] is None
    assert validate_compound_config({"governance_docs_labels": ["b", "a", "b"]}) == {"governance_docs_labels": ["b", "a"]}
    for v in (0, 1, "true", None):
        with pytest.raises(ValidationError):
            validate_compound_config({"auto_create_governance_tasks": v})
    assert validate_compound_config({"governance_docs_labels": []})["governance_docs_labels"] == []
    for v in ("tag", ["a b"], [""], ["a\x00"], ["x"] * 9, [1]):
        with pytest.raises(ValidationError):
            validate_compound_config({"governance_docs_labels": v})
    with pytest.raises(ValidationError):
        validate_compound_config({"auto_create_governance_task": True})


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], text=True, check=True,
                          capture_output=True, timeout=5).stdout.strip()


def snapshot(repo):
    git(repo, "add", "-A")
    tree = git(repo, "write-tree")
    commit = git(repo, "-c", "user.name=test", "-c", "user.email=test@example.org", "commit-tree", tree, "-m", "fixture")
    git(repo, "update-ref", "HEAD", commit)


@pytest.mark.parametrize("source", ["directory", "worktree", "bare"])
def test_drift_tracks_file_deletion_and_directory_density(tmp_path, source, monkeypatch):
    work = tmp_path / "work"
    guard = work / "tests/test_guard.py"
    owned = work / "src/module.py"
    for path in (guard, owned):
        path.parent.mkdir(parents=True)
        path.touch()
    # A similarly named file survives deletion.
    owned.with_suffix(".pyi").touch()
    if source != "directory":
        git(work, "init", "-q")
        snapshot(work)
    repo = work
    if source == "bare":
        repo = tmp_path / "bare"
        git(tmp_path, "clone", "--bare", "-q", str(work), str(repo))
    spec = project(repo, slow_max_cards_per_dir=2)
    cards = [card("a"), card("b", "src/"), card("draft", "gone", status="draft")]
    c.clear_compound_card_cache()
    before = c.scan_compound_card_drift(spec, cards)
    assert before == {"broken_anchor_cards": [], "broken_anchor_count": 0, "error": None,
                      "cards_per_dir": {"docs/solutions": 2}, "max_cards_per_dir": 2,
                      "crowded_dirs": [{"dir": "docs/solutions", "count": 2}]}
    calls = []
    real_git = c.cards._git
    def traced(repo, *args):
        calls.append(args[0])
        return real_git(repo, *args)
    monkeypatch.setattr(c.cards, "_git", traced)
    assert c.scan_compound_card_drift(spec, cards) == before and "ls-tree" not in calls
    guard.unlink()
    owned.unlink()
    if source != "directory":
        snapshot(work)
        if source == "bare":
            git(repo, "fetch", "-q", str(work), "+HEAD:" + git(repo, "symbolic-ref", "HEAD"))
    drift = c.scan_compound_card_drift(spec, cards)
    assert drift["broken_anchor_cards"] == [
        {"card_id": cid, "rel_path": cards[i].rel_path, "missing_paths": missing,
         "status": "paused", "missing_anchor_files": [], "missing_symbols": [],
         "missing_guard_test": "./tests/test_guard.py", "missing_code_anchors": []}
        for i, (cid, missing) in enumerate((("a", ["src/module.py"]), ("b", [])))]
    assert drift["broken_anchor_count"] == 2
    c.clear_compound_card_cache()
    calls.clear()
    assert c.scan_compound_card_drift(spec, cards) == drift
    assert ("ls-tree" in calls) == (source != "directory")
    failed = c.scan_compound_card_drift(spec, cards, repo_dir=tmp_path / "absent")
    assert failed["error"] and failed["broken_anchor_count"] == 0 and failed["broken_anchor_cards"] == []


@pytest.mark.parametrize("source", ["directory", "worktree", "bare"])
def test_code_anchor_drift_uses_one_snapshot_and_scoped_names(tmp_path, source, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    py = work / "module.py"
    py.write_text("A = B = 1\nC: int = 2\ndef run(): pass\nclass Outer:\n"
                  "    field: int\n    class Inner:\n        async def method(self): pass\n")
    ts = work / "view.ts"
    ts.write_text("export const Render = 1;\n")
    (work / "invalid.py").write_text("def broken(:\n")
    repo = work
    if source != "directory":
        git(work, "init", "-q")
        snapshot(work)
        if source == "bare":
            repo = tmp_path / "bare"
            git(tmp_path, "clone", "--bare", "-q", str(work), str(repo))
    anchors = ("./module.py", "module.py:", "module.py:A", "module.py:B", "module.py:C", "module.py:run",
               "module.py:Outer", "module.py:Outer.field", "module.py:Outer.Inner.method", "view.ts:ui.Render")
    missing = ("module.py:method", "module.py:Outer.method", "module.py:A.attr", "view.ts:Rend",
               "invalid.py:broken", "absent.js")
    sample = card("anchor", "./module.py", guard_test=None, code_anchors=anchors + missing)
    def scan():
        drift = c.scan_compound_card_drift(project(repo), [sample])
        assert drift["error"] is None and drift["broken_anchor_count"] == 1
        broken, = drift["broken_anchor_cards"]
        assert broken["missing_paths"] == [] and broken["missing_guard_test"] is None
        return tuple(broken["missing_code_anchors"])

    assert scan() == missing
    py.write_text(py.read_text().replace("run()", "renamed()").replace("method(", "changed(").replace("B =", "D ="))
    ts.write_text("export const RenderMore = 1;\n")
    if source != "directory":
        with monkeypatch.context() as m:
            calls = []
            git_read = c.cards._git
            def traced(repo, *args):
                calls.append(args[0])
                return git_read(repo, *args)
            m.setattr(c.cards, "_git", traced)
            assert scan() == missing
            assert calls == ["rev-parse"]
            c.clear_compound_card_cache()
            assert scan() == missing
            assert calls.count("cat-file") == 3
        snapshot(work)
        if source == "bare":
            git(repo, "fetch", "-q", str(work), "+HEAD:" + git(repo, "symbolic-ref", "HEAD"))
    assert scan() == ("module.py:B", "module.py:run", "module.py:Outer.Inner.method", "view.ts:ui.Render", *missing)


def test_directory_anchor_cannot_read_through_external_symlink(tmp_path):
    repo = tmp_path / "snapshot"
    repo.mkdir()
    (tmp_path / "outside.py").write_text("secret = 1")
    (repo / "link.py").symlink_to(tmp_path / "outside.py")
    sample = card("link", "link.py", guard_test=None, code_anchors=("link.py:secret",))
    drift = c.scan_compound_card_drift(project(repo), [sample])
    assert drift["error"] is None
    assert drift["broken_anchor_cards"][0]["missing_code_anchors"] == ["link.py:secret"]


def test_git_anchor_blob_uses_oid_from_file_listing(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q")
    module = tmp_path / "module.py"
    module.write_text("live = 1")
    snapshot(tmp_path)
    original = git(tmp_path, "rev-parse", "HEAD")
    git_read = c.cards._git
    def advance_after_listing(repo, *args):
        result = git_read(repo, *args)
        if args[0] == "ls-tree" and args[-1] == original:
            module.write_text("renamed = 1")
            snapshot(repo)
        return result
    monkeypatch.setattr(c.cards, "_git", advance_after_listing)
    sample = card("pinned", "module.py", guard_test=None, code_anchors=("module.py:live",))
    spec = project(tmp_path)
    assert c.scan_compound_card_drift(spec, [sample])["broken_anchor_count"] == 0
    assert c.scan_compound_card_drift(spec, [sample])["broken_anchor_cards"][0]["missing_code_anchors"] == ["module.py:live"]


def test_balanced_selection_and_compact_utf8_overflow():
    a, b = "src/long_module.py", "src/b.py"
    cards = [card("a", a), card("b", a, mechanism="界" * 85), card("c", b), card("d", a)]
    def match(**cfg):
        return c.match_compound_cards_for_task(cards, [a, b], config=project(max_injected_cards=2, **cfg).config, now=NOW)
    result = match()
    assert result["matched_card_ids"] == ["a", "c"]
    assert result["more_cards"][0] == {"id": "b", "path": cards[1].rel_path, "mechanism": "界" * 77 + "..."}
    for cap in (100, 250, 350):
        result = match(max_overflow_bytes=cap, max_overflow_pointers=1)
        assert len(result["more_cards"]) == 1
        assert result["more_cards_bytes"] == len(json.dumps(result["more_cards"], ensure_ascii=False,
                                                            separators=(",", ":")).encode()) <= cap
    assert match(max_overflow_pointers=0)["more_cards_bytes"] == 2
    tight = match(max_injected_bytes=120)
    assert len(tight["lessons"]) < 2 and tight["more_cards"]


def test_repository_solution_cards_have_live_anchors_and_directory_stats():
    spec = project(Path(__file__).resolve().parents[1])
    loaded = c.load_compound_cards(spec)
    assert loaded["error"] is None and loaded["invalid_cards"] == []
    active = [card for card in loaded["cards"] if card.status == "active"]
    assert len(active) >= 6 and sum(len(card.code_anchors) for card in active) >= 17
    drift = c.scan_compound_card_drift(spec, loaded["cards"])
    assert drift["error"] is None and drift["broken_anchor_count"] == 0 and drift["broken_anchor_cards"] == []
    assert drift["max_cards_per_dir"] == max(drift["cards_per_dir"].values()) > 0


@pytest.mark.parametrize("enabled,inject", [(True, True), (True, False), (False, True)])
def test_guide_describes_author_lessons_only_when_enabled(db, enabled, inject):
    app = ControlPlaneApp(db)
    app.projects.update_config(project(enabled=enabled, inject_author=inject))
    response = app.dispatch("GET", "/v1/projects/demo/guide")
    assert response.status == 200
    rules = [line for line in response.body["markdown"].splitlines() if "compound_lessons" in line]
    if enabled and inject:
        rule, = rules
        for key in ("context", "land"):
            assert response.body["markdown"].count(response.body["commands"][key]) == 1
        for term in ("claiming", "compound_mount.catalog", "mechanism", "check", "before coding",
                     "before landing", "compound_more_cards", "overlapping modules"):
            assert term in rule
    else:
        assert rules == []


@pytest.mark.parametrize("task_state", ["ready", "claimed", "rework"])
@pytest.mark.parametrize("holdout", [False, True])
def test_author_receipts_require_active_work(db, tmp_path, task_state, holdout):
    spec = project(tmp_path, inject_author=True, holdout_pct=50 if holdout else 0)
    (tmp_path / "src").mkdir()
    (tmp_path / "src/module.py").touch()
    for cid in ("one", "two"):
        write_card(tmp_path, cid, verified=datetime.now(UTC).date().isoformat())
    task = TaskBoard(db).add_task("demo", TaskSpec("T-1", "Task", owned_paths=("src/module.py",)))
    if task_state == "claimed":
        task = TaskBoard(db).claim_task("demo", task.task_id, owner_thread="author", harness="codex")
    else:
        # A synthetic rework projection lacks an active claim and must not record exposure.
        task = replace(task, state=task_state)
    ctx = {}
    attach_author_compound_lessons(ctx, spec, task, author_view=True, db=db)
    if holdout:  # T-1 is in the first half of the holdout buckets.
        assert ctx == {"compound_mount": {"count": 0, "cards": [], "message": "本次已自动挂载 0 条避坑经验卡"}}
    else:
        assert [item["id"] for item in ctx["compound_lessons"]] == ["one"]
        assert [item["id"] for item in ctx["compound_more_cards"]] == ["two"]
    receipts = c.load_compound_telemetry(db, "demo")["receipts"]
    if task_state != "claimed":
        assert receipts == {}
    else:
        assert receipts["T-1"]["holdout"] is holdout
        assert receipts["T-1"]["card_ids"] == ([] if holdout else ["one"])


def test_context_disabled_without_io_and_enabled_projection(db, tmp_path, monkeypatch):
    task = TaskBoard(db).add_task("demo", TaskSpec("T-1", "Task", owned_paths=("src/module.py",)))
    with monkeypatch.context() as m:
        m.setattr(c.cards, "load_compound_cards", lambda *a, **kw: pytest.fail("disabled read performed IO"))
        assert c.project_task_compound_context(project(), task) == {
            "lessons": [], "more_cards": [], "matched_card_ids": [], "omitted_reason": "disabled",
            "holdout": False, "total_bytes": 2, "more_cards_bytes": 2}
    for cid in ("one", "two"):
        write_card(tmp_path, cid)
    (tmp_path / "src").mkdir()
    (tmp_path / "src/module.py").touch()
    spec = project(tmp_path, inject_author=True)
    ctx = c.project_task_compound_context(spec, task, now=NOW)
    assert ctx["matched_card_ids"] == ["one"] and ctx["more_cards"][0]["id"] == "two"
    assert c.project_task_compound_lessons(spec, task, now=NOW) == ctx["lessons"]


def test_author_projection_skips_only_broken_matches_and_fails_open(db, tmp_path, monkeypatch):
    spec = project(tmp_path, inject_author=True, max_injected_cards=2)
    task = TaskBoard(db).add_task("demo", TaskSpec("T-1", "Task", owned_paths=("src/module.py",)))
    (tmp_path / "src").mkdir()
    (tmp_path / "src/module.py").write_text("def current(): pass")
    write_card(tmp_path, "broken", anchors=["src/module.py:old"])
    def context(**kw):
        return c.project_task_compound_context(spec, task, now=NOW, **kw)
    ctx = context()
    assert ctx["omitted_reason"] == "broken_anchor" and ctx["lessons"] == [] and ctx["more_cards"] == []
    assert context(matched_rubrics=["broken"])["omitted_reason"] is None
    write_card(tmp_path, "healthy")
    ctx = context()
    assert ctx["matched_card_ids"] == ["healthy"] and ctx["omitted_reason"] is None and ctx["more_cards"] == []

    def unavailable(repo):
        raise OSError("unreadable snapshot")
    monkeypatch.setattr(c.cards, "_repository_files", unavailable)
    assert context()["matched_card_ids"] == ["broken", "healthy"]


def test_receipts_idempotence_contention_and_pruning(db, monkeypatch):
    record = c.record_compound_injection_receipt
    assert record(db, "demo", "old", card_ids=["b", "a", "a"], now=NOW)
    assert not record(db, "demo", "old", card_ids=["a", "b"], now=NOW + 1)
    version, first = db.kv_get("demo", "compound", "telemetry")
    assert version == 1 and first["receipts"]["old"] == {"card_ids": ["a", "b"], "holdout": False, "recorded_at": NOW,
        "mounts": [], "exposures": {cid: {"first_injected_at": NOW, "card_version": None} for cid in ("a", "b")}}
    assert record(db, "demo", "old", card_ids=[], holdout=True, now=NOW + 2)
    for i in range(400):
        assert record(db, "demo", str(i), card_ids=["a"], now=NOW + 3 + i)
    receipts = c.load_compound_telemetry(db, "demo")["receipts"]
    assert len(receipts) == 400 and "old" not in receipts
    assert record(db, "demo", "old", card_ids=["a"], card_versions={"a": "new-version"}, now=NOW + 404)
    first_a = c.load_task_receipts(db, "demo", ["old"])["old"]["exposures"]["a"]
    assert first_a == {"first_injected_at": NOW, "card_version": None}
    from dcp.core.db import DatabaseBusyError
    def busy(*args, **kwargs):
        raise DatabaseBusyError("busy")
    monkeypatch.setattr(db, "kv_cas_put_in_tx", busy)
    assert not record(db, "demo", "new", card_ids=["new"])
    assert c.load_compound_state(db, "demo")[0] == 0


def test_roi_cohorts_and_dossier(db, tmp_path):
    spec = project(tmp_path)
    for cid, date in (("hit", "2025-01-15"), ("unused", "2025-01-18"), ("fresh", "2025-01-19")):
        write_card(tmp_path, cid, date)
    board = TaskBoard(db)
    for tid in ("ok", "reject", "audit-case", "hold", "held-reject", "unmatched", "old", "govern", "working"):
        when = NOW - 31 * DAY if tid == "old" else NOW
        ctx = {"review_reject_count": int(tid in ("reject", "held-reject"))}
        board.add_task("demo", TaskSpec(tid, tid, labels=("compound:governance",) if tid == "govern" else (),
                                        context=ctx), now=when)
        if tid != "unmatched":
            held = tid in ("hold", "held-reject")
            c.record_compound_injection_receipt(db, "demo", tid, card_ids=[] if held else ["hit"], holdout=held, now=when)
    db.append_audit(project_id="demo", entity_type="task", entity_id="audit-case", action="review_rejected",
                    actor="test", diff={}, now=NOW - 16 * DAY)
    with db.write() as conn:
        conn.execute("UPDATE tasks SET state='done' WHERE task_id != 'working'")
    c.collect_compound_signals(db, spec, now=NOW)
    # Incremental collection retains 30-day audit evidence beyond the 14-day KPI window.
    roi = c.collect_compound_signals(db, spec, now=NOW)["roi_summary"]
    assert roi["card_metrics"]["hit"] == {"hit_tasks_30d": 4, "done_tasks_30d": 3, "first_pass_done_30d": 1,
                                        "rework_after_inject_30d": 0, "first_pass_rate": 0.333,
                                        "low_effectiveness": True, "zero_hit_30d": False}
    assert [roi[k + "_first_pass_rate"] for k in ("injected", "holdout", "unmatched")] == [0.333, 0.5, 1.0]
    assert roi["low_effectiveness_cards"] == ["hit"] and roi["zero_hit_cards"] == ["unused"]
    submit_report(db, spec, report(proposal("guard_test") | {"evidence_tasks": ["audit-case"]}), now=NOW)
    dossier = c.build_compound_distill_dossier(db, spec, now=NOW)
    assert "card_metrics" not in dossier["roi_summary"]
    assert dossier["roi_summary"]["low_effectiveness_cards"] == ["hit"]
    hit = next(item for item in dossier["active_cards"] if item["id"] == "hit")
    assert hit["hit_tasks_30d"] == 4 and hit["rework_after_inject_30d"] == 0
    assert len(dossier["card_drift"]["broken_anchor_cards"]) == 3
    assert set(dossier["pending_proposals"][0]) == {"proposal_id", "kind", "title", "target_paths", "status"}


def test_hygiene_thresholds_cooldown_and_independent_volume():
    sample = {"card_health": {"broken_anchor_count": 1, "expired": 2, "invalid": 1, "active": 20},
              "card_drift": {"max_cards_per_dir": 3}, "pending_proposals": [{"status": "pending"}] * 6,
              "roi_summary": {"low_effectiveness_cards": ["a"]}}
    reasons = ["broken_anchors", "expired_cards", "invalid_cards",
               "pending_proposals_backlog"]
    triggers = c.evaluate_compound_triggers(sample, {}, now=NOW)
    assert triggers["slow"]["hygiene_due"] and triggers["reasons"] == reasons
    sample["last_slow_run_at"] = NOW
    cooled = c.evaluate_compound_triggers(sample, {}, now=NOW + 21599)
    assert not cooled["due"] and cooled["slow"]["hygiene_reasons"] == reasons
    assert c.evaluate_compound_triggers(sample, {}, now=NOW + 21600)["slow"]["due"]
    sample["done_task_ids_since_slow"] = list(range(50))
    volume = c.evaluate_compound_triggers(sample, project(slow_min_interval_seconds=3600).config, now=NOW + 3600)
    assert volume["slow"]["volume_due"] and not volume["slow"]["hygiene_due"]


def test_schema_v2_and_legacy_defaults(db):
    def strict(node):
        assert "pattern" not in node and "maxItems" not in node
        if node["type"] == "object":
            assert node["required"] == list(node["properties"]) and node["additionalProperties"] is False
            for child in node["properties"].values():
                strict(child)
        if node["type"] == "array":
            strict(node["items"])
        if isinstance(node["type"], list):
            assert node["type"] == ["string", "null"]
    strict(c.COMPOUND_DISTILL_SCHEMA)
    schema = c.COMPOUND_DISTILL_SCHEMA["properties"]["proposals"]["items"]
    assert schema["properties"]["plain_summary"] == {"type": "string"}
    assert "plain_summary" in schema["required"]
    valid_payload = report(proposal("guard_test") | {"plain_summary": "Owners can rely on the submitted result."})
    assert c.validate_compound_distill_report(valid_payload) == valid_payload
    for bad_ps in (None, "", "   ", "x" * 401):
        with pytest.raises(ValidationError):
            c.validate_compound_distill_report(report(proposal("guard_test") | {"plain_summary": bad_ps}))
    missing_ps = {k: v for k, v in proposal("guard_test").items() if k != "plain_summary"}
    with pytest.raises(ValidationError):
        c.validate_compound_distill_report(report(missing_ps))
    for field in ("merge_candidates", "renew_candidates"):
        assert field in c.COMPOUND_DISTILL_SCHEMA["required"]
    raw = report(merge_candidates=[MERGE], renew_candidates=[RENEW])
    assert c.validate_compound_distill_report(raw) == raw
    submit_report(db, project(), report(), now=NOW)
    latest = state(db)["recent_runs"][-1]
    assert latest["merge_candidates"] == latest["renew_candidates"] == []
    for change in ({"merge_candidates": [MERGE] * 11}, {"renew_candidates": [RENEW] * 21},
                   *({"merge_candidates": [MERGE | delta]} for delta in (
                       {"source_card_ids": ["x"]}, {"source_card_ids": ["a", ""]}, {"target_path": "src/"}))):
        with pytest.raises(ValidationError):
            c.validate_compound_distill_report(raw | change)


def governed(repo=None, **settings):
    spec = project(repo, governance_labels=["category", "bug"], governance_docs_labels=["docs", "category"],
                   governance_priority=115, **settings)
    return replace(spec, config={**spec.config, "task_display_prefixes": [{"label": "category", "prefix": "CAT"}],
                                 "goal_catalog": {"require_category_label": True}})


def test_adoption_dismissal_migration_and_labels(governance_db):
    db = governance_db
    docs, code, rejected = [proposal(kind) for kind in ("solution_card", "guard_test", "process_fix")]
    spec = governed(test_conventions_path="guide/testing.md")
    # Upgrade v1 persisted entries on read and retain their original run provenance.
    db.kv_cas_put("demo", "compound", "current", {"pending_proposals": [docs | {"run_id": "v1"}]}, expected_version=0)
    submit_report(db, spec, report(code, rejected, docs), now=NOW)
    expected_id = "prop-" + sha256_json([docs[k] for k in ("kind", "title", "target_paths", "mechanism")])[:10]
    assert c.compute_proposal_id(docs) == expected_id
    entries = state(db)["pending_proposals"]
    assert len(entries) == 3 and entries[0]["run_id"] == "v1"
    assert all(p["adopted_task_id"] is p["dismissed_reason"] is None and p["status"] == "pending" for p in entries)
    with pytest.raises(NotFoundError):
        c.adopt_compound_proposal(db, spec, "unknown")
    adopted = c.adopt_compound_proposal(db, spec, expected_id, actor="alice", now=NOW)
    task = adopted["task"]
    assert task["task_id"].startswith("CAT-") and task["priority"] == 115
    assert task["owned_paths"] == [f"docs/solutions/{expected_id}.md"]
    assert task["context"]["labels"] == ["category", "bug", "docs", "compound:governance"]
    assert any("load_compound_cards" in ac for ac in task["acceptance"])
    with pytest.raises(ConflictError, match="budget exhausted"):
        c.adopt_compound_proposal(db, spec, c.compute_proposal_id(code), enforce_budget=True)
    second_receipt = c.adopt_compound_proposal(db, spec, c.compute_proposal_id(code), now=NOW)
    assert set(second_receipt) == {"task", "task_id", "kind", "proposal_id"}
    second = second_receipt["task"]
    assert second["owned_paths"] == code["target_paths"]
    description = TaskBoard(db).read_task_text("demo", second["task_id"], "description")["text"]
    assert "Use tests/" not in description
    for phrase in ("target_paths", "existing fixtures", "observable", "CI selector", "`guide/testing.md`"):
        assert phrase in description
    assert code["check"] in second["acceptance"]
    assert any(all(s in ac for s in ("project test path", "CI selector", "guide/testing.md")) for ac in second["acceptance"])
    assert second["context"]["labels"] == ["category", "bug", "compound:governance"]
    rid = c.compute_proposal_id(rejected)
    dismissed = c.dismiss_compound_proposal(db, spec, rid, reason="x" * 303, now=NOW)
    assert dismissed == {"proposal_id": rid, "status": "dismissed", "reason": "x" * 300}
    for operation in (c.dismiss_compound_proposal, c.adopt_compound_proposal):
        with pytest.raises(ConflictError):
            operation(db, spec, expected_id)
        with pytest.raises(ConflictError):
            operation(db, spec, rid)
    submit_report(db, spec, report(rejected, code, docs), now=NOW + 1)
    saved = state(db)
    assert len(saved["pending_proposals"]) == 3 and saved["dismissed_proposal_ids"] == [rid]
    assert saved["adopted_proposal_ids"] == [expected_id, c.compute_proposal_id(code)]
    assert {p["status"] for p in saved["pending_proposals"]} == {"adopted", "dismissed"}
    assert db.list_audit("demo", action="proposal_adopted", entity_id=expected_id)[0]["actor"] == "alice"


def test_curate_consolidates_all_docs_work_and_overview(governance_db, tmp_path):
    db = governance_db
    spec = governed(tmp_path)
    with pytest.raises(ConflictError, match="no actionable"):
        c.create_compound_curate_task(db, spec)
    write_card(tmp_path, "expired", "2024-01-12")
    write_card(tmp_path, "broken", anchors=["src/module.py:retired"])
    (tmp_path / "docs/solutions/invalid.md").write_text("invalid")
    docs = [proposal("solution_card", f"New card {i}") for i in range(5)]
    c.collect_compound_signals(db, spec, now=NOW)
    raw = report(*docs, proposal("process_fix"), retire_candidates=[RETIRE], merge_candidates=[MERGE], renew_candidates=[RENEW])
    submit_report(db, spec, raw, now=NOW)
    receipt = c.create_compound_curate_task(db, spec, now=NOW + 1)
    assert receipt["bundled_counts"] == {"solution_cards": 4, "expired_card_ids": 1, "invalid_cards": 1,
                                         "broken_anchor_cards": 2, "merge_candidates": 1,
                                         "renew_candidates": 1, "retire_candidates": 1}
    task = receipt["task"]
    assert task["owned_paths"] == ["docs/solutions"] and task["context"]["compound_governance"]
    description = TaskBoard(db).read_task_text("demo", task["task_id"], "description")["text"]
    repairs = description.split("## Fix Broken Anchors\n")[1].split("\n## ")[0]
    assert "src/module.py:retired" in repairs
    assert task["priority"] == 115 and "docs" in task["context"]["labels"]
    with pytest.raises(ConflictError, match="budget exhausted"):
        c.create_compound_curate_task(db, spec, now=NOW + 2)
    view = c.build_compound_global_overview(db, [spec], now=NOW + 2)
    proj, = view["projects"]
    assert proj["last_curate_task_id"] == task["task_id"] and proj["last_curate_at"] == NOW + 1
    assert view["summary"]["total_broken_anchors"] == proj["card_drift"]["broken_anchor_count"] == 2
    assert view["summary"]["roi_summary"]["injected_done_30d"] == 0
    assert proj["roi_summary"]["zero_hit_cards"] == ["broken", "expired"]
    assert view["summary"]["total_pending_proposals"] == 2
    bundled = [p for p in view["global_proposals"] if p["status"] == "adopted"]
    assert len(bundled) == 4 and all(p["adopted_task_id"] == task["task_id"] for p in bundled)
    assert view["global_runs"][0]["merge_candidates"] == [MERGE]


def test_status_and_overview_project_bounded_task_details_with_one_board_read(db, monkeypatch):
    spec = governed()
    board = TaskBoard(db)
    title = ("Check submitted result " * 7).strip()
    reason = ("Waiting for confirmation " * 6).strip()
    ids = [f"evidence-{i}" for i in range(8)]
    for tid in ids:
        board.add_task("demo", TaskSpec(task_id=tid, title=f"{tid} {title}"), now=NOW)
    for i in reversed(range(11)):
        board.add_task("demo", TaskSpec(task_id=f"gov-{i:02}", title=title, depends_on=tuple(ids),
                                       context={"kind": "guard_test"}, labels=("compound:governance",)),
                       blocked_reason=reason, now=NOW + (i == 0))
    proposals = [
        ({k: v for k, v in proposal("guard_test", str(i)).items() if k != "plain_summary"}
         | {"evidence_tasks": ["missing", *ids]} | extra)
        for i, extra in enumerate(({}, {"plain_summary": None}, {"plain_summary": "Prevent lost updates."}))
    ]
    db.kv_cas_put("demo", "compound", "current", {"pending_proposals": proposals})

    reads = []
    list_tasks = TaskBoard.list_tasks
    def counted(board, pid):
        reads.append(pid)
        return list_tasks(board, pid)
    monkeypatch.setattr(TaskBoard, "list_tasks", counted)
    status = c.build_compound_status_view(db, spec, now=NOW)
    overview = c.build_compound_global_overview(db, [spec], now=NOW)
    assert reads == ["demo", "demo"]
    project_view, = overview["projects"]
    assert project_view["pending_proposals"] == overview["global_proposals"]
    for view in (status, project_view):
        assert view["open_governance_tasks"] == 11
        assert view["open_governance_items"] == [
            {"task_id": f"gov-{i:02}", "title": title[:120], "state": "blocked", "kind": "guard_test",
             "depends_on": ids[:5], "blocked_reason": reason[:120]} for i in range(1, 11)
        ]
        for public, original in zip(view["pending_proposals"], proposals, strict=True):
            assert public["evidence_task_titles"] == {tid: f"{tid} {title}"[:120] for tid in ids[:7]}
            assert ("plain_summary" in public) == ("plain_summary" in original)
            assert public.get("plain_summary") == original.get("plain_summary")


@pytest.mark.parametrize("kinds,fields,card_health,expected", [
    (["guard_test"], {}, "broken", "curate"),
    (["guard_test"], {}, "invalid", "curate"),
    (["guard_test"], {"merge_candidates": [MERGE]}, None, "curate"),
    (["guard_test", "solution_card"], {}, None, "curate"),
    (["guard_test"], {"retire_candidates": [RETIRE], "renew_candidates": [RENEW]}, "expired", "guard_test"),
    ([], {"retire_candidates": [RETIRE]}, None, "curate"),
    ([], {"renew_candidates": [RENEW]}, None, "curate"),
    ([], {}, "expired", "curate"),
])
def test_auto_governance_priority_and_docs_labels(governance_db, tmp_path, kinds, fields, card_health, expected):
    db = governance_db
    spec = governed(tmp_path, auto_create_governance_tasks=True)
    if card_health == "broken":
        write_card(tmp_path, "missing-anchor")
    elif card_health == "invalid":
        write_card(tmp_path, "invalid").write_text("missing frontmatter")
    elif card_health == "expired":
        write_card(tmp_path, "old", verified="2024-01-01")
        (tmp_path / "src").mkdir()
        (tmp_path / "src/module.py").touch()
    raw = report(*(proposal(kind) for kind in kinds), **fields)
    result = submit_report(db, spec, raw, now=NOW)
    task, = governance_tasks(db)
    assert result["auto_created_task"] == {"task_id": task.task_id, "kind": expected}
    assert ("docs" in task.context["labels"]) == (expected == "curate")


@pytest.mark.parametrize("kind", ["guard_test", "solution_card", "rubric_update", "process_fix"])
def test_auto_creates_one_and_excludes_governance_from_collection(governance_db, kind):
    db = governance_db
    spec = project(auto_create_governance_tasks=True, max_open_governance_tasks=1, governance_docs_labels=["docs"],
                   slow_pending_proposals_threshold=2)
    other = proposal("guard_test", "Second proposal")
    r = submit_report(db, spec, report(proposal(kind)), now=NOW)
    tid = r["auto_created_task"]["task_id"]
    assert r["auto_created_task"]["kind"] == ("curate" if kind == "solution_card" else kind)
    queued = report(other, proposal("guard_test", "Third proposal") | {"target_paths": ["src/other.py"]})
    assert submit_report(db, spec, queued, now=NOW + 1)["auto_created_task"] is None
    assert c.collect_compound_signals(db, spec, now=NOW + 1)["auto_drained_task"] is None
    board = TaskBoard(db)
    task, = governance_tasks(db)
    expected_labels = ["chore", "docs"] if kind == "solution_card" else ["chore"]
    assert task.context["labels"] == [*expected_labels, "compound:governance"]
    board.update_task_context("demo", tid, {"review_reject_count": 2}, now=NOW + 2)
    with db.write() as conn:
        conn.execute("UPDATE tasks SET state='done'")
    c.record_compound_injection_receipt(db, "demo", tid, card_ids=["abc"])
    assert c.collect_compound_signals(db, project(), now=NOW + 2)["auto_drained_task"] is None
    assert c.collect_compound_signals(db, spec, now=NOW + 2, require_enabled=False)["auto_drained_task"] is None
    collected = c.collect_compound_signals(db, spec, now=NOW + DAY // 2)
    assert not collected["triggers"]["due"] and collected["roi_summary"]["injected_done_30d"] == 0
    assert state(db)["pending_evidence"] == {} and state(db)["done_task_ids_since_slow"] == []
    drained = collected["auto_drained_task"]
    created, = [t for t in governance_tasks(db) if t.task_id != tid]
    assert drained == {"kind": "guard_test", "task_id": created.task_id, "proposal_id": c.compute_proposal_id(other)}
    assert "docs" not in created.context["labels"]
    assert [p["status"] for p in state(db)["pending_proposals"]] == ["adopted", "adopted", "pending"]
    assert c.collect_compound_signals(db, spec, now=NOW + DAY)["auto_drained_task"] is None


@pytest.mark.parametrize("entrypoint", ["drain", "empty_distill", "current_distill"])
@pytest.mark.parametrize("count", [3, 5])
def test_auto_bundles_only_pending_same_file_guard_tests(governance_db, entrypoint, count):
    db = governance_db
    path = "pkg/tests/test_inputs.py"
    checks = [proposal("guard_test", f"Input case {i}") | {"check": f"Reject invalid input {i}", "target_paths": [path]}
              for i in range(count)]
    primary = checks[0]
    unrelated = proposal("guard_test", "Other file") | {"target_paths": ["pkg/tests/test_other.py"]}
    overlap = proposal("guard_test", "Additional target") | {"target_paths": [path, "pkg/input.py"]}
    other_kind = proposal("process_fix") | {"target_paths": [path]}
    backlog = [unrelated, overlap, other_kind, *checks[1:-1]]
    current = report()
    if entrypoint == "current_distill":
        current = report(primary, checks[-1])
    else:
        backlog = [primary, *backlog, checks[-1]]
    submit_report(db, governed(), report(*backlog), now=NOW)
    spec = governed(auto_create_governance_tasks=True, test_conventions_path="guide/testing.md")
    if entrypoint == "drain":
        receipt = c.drain_pending_compound_governance(db, spec, now=NOW + 1)
    else:
        receipt = submit_report(db, spec, current, now=NOW + 1)["auto_created_task"]
        assert state(db)["recent_runs"][-1]["auto_created_task"] == receipt

    board = TaskBoard(db)
    task, = governance_tasks(db)
    bundled = checks[:4]
    ids = [c.compute_proposal_id(p) for p in bundled]
    assert receipt == {"task_id": task.task_id, "kind": "guard_test", "proposal_id": ids[0], "bundled_proposal_ids": ids}
    assert task.context["proposal_ids"] == ids and task.context["proposal_id"] == ids[0]
    assert task.context["kind"] == "guard_test" and "docs" not in task.context["labels"]
    assert task.owned_paths == (path,)
    assert primary["title"] in task.title and str(len(ids)) in task.title and len(task.title) <= 160
    description = board.read_task_text("demo", task.task_id, "description")["text"]
    for i, p in enumerate(bundled, 1):
        assert f"## Check {i}\n{p['title']}" in description
        assert p["check"] in description and p["check"] in task.acceptance
    assert "`guide/testing.md`" in description.split(f"## Check {len(ids)}")[-1]
    assert any("original failure and passes after the fix" in ac for ac in task.acceptance)
    assert any("guide/testing.md" in ac and "CI selector" in ac for ac in task.acceptance)
    saved = state(db)
    assert saved["adopted_proposal_ids"] == ids
    for p in saved["pending_proposals"]:
        expected = ("adopted", task.task_id) if p["proposal_id"] in ids else ("pending", None)
        assert (p["status"], p["adopted_task_id"]) == expected


def test_manual_adoption_leaves_same_targets_for_automatic_governance(governance_db):
    db = governance_db
    paths = ["pkg/tests/test_input.py", "pkg/tests/test_output.py"]
    proposals = [proposal("guard_test", f"Case {i}") | {"target_paths": paths} for i in range(4)]
    proposals[-1]["target_paths"] = [f"./{path}" for path in reversed(paths)]
    ids = [c.compute_proposal_id(p) for p in proposals]
    spec = governed()
    submit_report(db, spec, report(*proposals), now=NOW)
    c.dismiss_compound_proposal(db, spec, ids[0], now=NOW)
    single = c.adopt_compound_proposal(db, spec, ids[2], now=NOW)
    assert set(single) == {"task_id", "kind", "proposal_id", "task"}
    assert single["proposal_id"] == ids[2] and "proposal_ids" not in single["task"]["context"]
    auto = governed(auto_create_governance_tasks=True, max_open_governance_tasks=2)
    bundled = c.drain_pending_compound_governance(db, auto, now=NOW + 1)
    assert bundled["bundled_proposal_ids"] == [ids[1], ids[3]]
    entries = state(db)["pending_proposals"]
    assert entries[0]["status"] == "dismissed" and entries[2]["adopted_task_id"] == single["task_id"]


@pytest.mark.parametrize("entrypoint", ["collect", "distill"])
def test_backlog_bundles_solution_cards_before_oldest_code_proposal(governance_db, entrypoint):
    db = governance_db
    code = proposal("guard_test")
    cards = [proposal("solution_card", title) for title in ("First card", "Second card")]
    submit_report(db, governed(), report(code, *cards), now=NOW)
    spec = governed(auto_create_governance_tasks=True, max_open_governance_tasks=2)

    def create_next(ts):
        if entrypoint == "collect":
            return c.collect_compound_signals(db, spec, now=ts)["auto_drained_task"]
        return submit_report(db, spec, report(), now=ts)["auto_created_task"]

    curate = create_next(NOW + 1)
    assert curate["kind"] == "curate"
    pending_code, *bundled = state(db)["pending_proposals"]
    assert pending_code["status"] == "pending"
    assert [p["adopted_task_id"] for p in bundled] == [curate["task_id"]] * 2
    assert create_next(NOW + 2)["kind"] == "guard_test"


def test_distill_prioritizes_current_proposals_over_queued_cards(governance_db):
    db = governance_db
    cards = [proposal("solution_card", f"Old card {i}") for i in range(4)]
    submit_report(db, governed(), report(*cards), now=NOW)
    spec = governed(auto_create_governance_tasks=True, max_open_governance_tasks=2)
    code = proposal("guard_test")
    assert submit_report(db, spec, report(code), now=NOW + 1)["auto_created_task"]["kind"] == "guard_test"
    fresh = proposal("solution_card", "Current card")
    created = submit_report(db, spec, report(fresh), now=NOW + 2)["auto_created_task"]
    assert created["kind"] == "curate"
    bundled = [p["title"] for p in state(db)["pending_proposals"] if p["adopted_task_id"] == created["task_id"]]
    assert bundled == [p["title"] for p in [*cards[:3], fresh]]


def test_empty_distill_prioritizes_due_docs_over_queued_code(governance_db):
    db = governance_db
    submit_report(db, governed(), report(proposal("guard_test")), now=NOW)
    spec = governed(auto_create_governance_tasks=True)
    routine = submit_report(db, spec, report(renew_candidates=[RENEW]), now=NOW + 1)
    assert routine["auto_created_task"]["kind"] == "curate"
    assert state(db)["pending_proposals"][-1]["status"] == "pending"


@pytest.mark.parametrize("entrypoint", ["drain", "distill"])
def test_queue_dismisses_removed_targets_and_adopts_next_live_proposal(governance_db, tmp_path, entrypoint):
    db = governance_db
    repo = tmp_path / "repo"
    tests = repo / "tests"
    tests.mkdir(parents=True)
    (tests / "existing.py").touch()
    removed = tests / "removed.py"
    removed.touch()
    git(repo, "init", "-q")
    snapshot(repo)
    stale = [
        proposal("process_fix") | {"target_paths": ["tests/removed.py"]},
        proposal("solution_card") | {"target_paths": ["tests/test_new_case.py"]},
        proposal("rubric_update") | {"target_paths": ["tests/new_package/test_case.py"]},
        proposal("guard_test", "Empty") | {"target_paths": []},
    ]
    new_test = proposal("guard_test") | {"target_paths": ["tests/removed.py", "./tests/test_new_case.py"]}
    later = proposal("process_fix", "Later") | {"target_paths": ["./tests/existing.py"]}
    submit_report(db, governed(repo), report(*stale, new_test, later), now=NOW)
    removed.unlink()
    snapshot(repo)
    removed.touch()  # The untracked copy cannot revive a target at HEAD.
    spec = governed(repo, auto_create_governance_tasks=True)
    if entrypoint == "drain":
        result = c.drain_pending_compound_governance(db, spec, actor="tester", now=NOW + 1)
    else:
        result = submit_report(db, spec, report(), actor="tester", now=NOW + 1)["auto_created_task"]
    created, = governance_tasks(db)
    assert result["kind"] == "guard_test" and result["task_id"] == created.task_id
    assert "docs" not in created.context["labels"]
    saved = state(db)
    assert [p["status"] for p in saved["pending_proposals"]] == ["dismissed"] * len(stale) + ["adopted", "pending"]
    assert saved["dismissed_proposal_ids"] == [c.compute_proposal_id(p) for p in stale]
    for p in saved["pending_proposals"][:len(stale)]:
        assert p["dismissed_reason"] == "target_removed_at_head"
        audit, = db.list_audit("demo", entity_id=p["proposal_id"], action="proposal_dismissed")
        assert audit["actor"] == "tester" and audit["diff"]["reason"] == p["dismissed_reason"]


@pytest.mark.parametrize("kind,path", [("solution_card", "./tests/unit/"), ("guard_test", "tests/unit/new_test.go"),
                                       ("process_fix", "tests/unit/new.test.ts"), ("rubric_update", "tests/unit/new.spec.js")])
def test_queue_keeps_existing_directories_and_new_test_filenames(governance_db, tmp_path, kind, path):
    db = governance_db
    (tmp_path / "tests/unit").mkdir(parents=True)
    (tmp_path / "tests/unit/existing.py").touch()
    p = proposal(kind) | {"target_paths": [path]}
    submit_report(db, governed(tmp_path), report(p), now=NOW)
    result = c.drain_pending_compound_governance(db, governed(tmp_path, auto_create_governance_tasks=True))
    assert result["kind"] == ("curate" if kind == "solution_card" else kind)
    assert state(db)["pending_proposals"][0]["adopted_task_id"] == result["task_id"]


def test_queue_dismissals_roll_back_together_on_audit_failure(governance_db, tmp_path, monkeypatch):
    db = governance_db
    queue = [proposal("process_fix"), proposal("solution_card")]
    submit_report(db, governed(tmp_path), report(*queue), now=NOW)
    append = db.append_audit
    def fail_second(**kw):
        if kw["action"] == "proposal_dismissed" and kw["entity_id"] == c.compute_proposal_id(queue[1]):
            raise RuntimeError("audit failed")
        return append(**kw)
    monkeypatch.setattr(db, "append_audit", fail_second)
    with pytest.raises(RuntimeError, match="audit failed"):
        c.drain_pending_compound_governance(db, governed(tmp_path, auto_create_governance_tasks=True))
    assert [p["status"] for p in state(db)["pending_proposals"]] == ["pending", "pending"]
    assert db.list_audit("demo", action="proposal_dismissed") == []


def test_auto_invalid_category_fails_open_and_task_creation_rolls_back(governance_db, monkeypatch):
    db = governance_db
    spec = project(auto_create_governance_tasks=True)
    spec = replace(spec, config={**spec.config, "goal_catalog": {"require_category_label": True}})
    p = proposal("guard_test")
    receipt = submit_report(db, spec, report(p, proposal("guard_test", "Second guard")), now=NOW)
    assert receipt["auto_created_task"] is None and "governance_labels" in receipt["auto_governance_skipped_reason"]
    assert state(db)["recent_runs"][-1]["run_id"] == receipt["run_id"]
    assert c.collect_compound_signals(db, spec, now=NOW + 1)["auto_drained_task"] is None
    assert state(db)["last_collect_at"] == NOW + 1
    original = db.append_audit
    def fail_at_adoption(**kw):
        if kw["action"] == "proposal_adopted":
            raise RuntimeError("audit failed")
        return original(**kw)
    monkeypatch.setattr(db, "append_audit", fail_at_adoption)
    with pytest.raises(RuntimeError, match="audit failed"):
        c.drain_pending_compound_governance(db, governed(auto_create_governance_tasks=True), now=NOW)
    saved = state(db)
    assert [(p["status"], p["adopted_task_id"]) for p in saved["pending_proposals"]] == [("pending", None)] * 2
    assert not saved["adopted_proposal_ids"] and not governance_tasks(db)


def test_racing_adoptions_share_one_budget_slot(governance_db):
    db = governance_db
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    spec = project()
    proposals = [proposal("guard_test", f"Check {i}") for i in range(2)]
    submit_report(db, spec, report(*proposals), now=NOW)
    ready = Barrier(2)
    def adopt(p):
        ready.wait(timeout=5)
        try:
            return c.adopt_compound_proposal(db, spec, c.compute_proposal_id(p), enforce_budget=True)["task_id"]
        except ConflictError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(adopt, proposals))
    task, = governance_tasks(db)
    assert sorted(x for x in outcomes if x) == [task.task_id]
    assert sorted(p["status"] for p in state(db)["pending_proposals"]) == ["adopted", "pending"]


def test_proposal_history_eviction_respects_tombstones(governance_db):
    db = governance_db
    spec = project()
    old = [proposal("guard_test", name) for name in ("adopt", "dismiss")]
    submit_report(db, spec, report(*old), now=NOW)
    c.adopt_compound_proposal(db, spec, c.compute_proposal_id(old[0]), now=NOW)
    c.dismiss_compound_proposal(db, spec, c.compute_proposal_id(old[1]), now=NOW)
    for batch in range(3):
        fresh = [proposal("rubric_update", f"Rule {batch}-{i}") for i in range(8)]
        submit_report(db, spec, report(*fresh), now=NOW + batch)
    before = state(db)["pending_proposals"]
    assert len(before) == 20 and all(p["status"] == "pending" for p in before)
    submit_report(db, spec, report(*old), now=NOW + 3)
    assert state(db)["pending_proposals"] == before


def test_global_rates_weight_completed_tasks(db):
    specs = [project(), ProjectSpec.from_dict({"project": {"id": "second"}})]
    ProjectRegistry(db).register(specs[1])
    for spec, count, passed in zip(specs, (1, 9), (1, 0)):
        db.kv_cas_put(spec.project_id, "compound", "current", {
            "roi_summary": {"injected_done_30d": count, "injected_first_pass_30d": passed,
                            "injected_first_pass_rate": passed / count}}, expected_version=0)
    roi = c.build_compound_global_overview(db, specs)["summary"]["roi_summary"]
    assert roi["injected_first_pass_rate"] == 0.1 and roi["holdout_first_pass_rate"] is None


def test_only_matching_healthy_cards_enter_holdout_and_broken_cards_reach_curate(db, tmp_path):
    spec = project(tmp_path, inject_author=True, holdout_pct=50)
    task = TaskBoard(db).add_task("demo", TaskSpec("T-1", "Parser", owned_paths=("src/module.py",)))
    (tmp_path / "src").mkdir()
    (tmp_path / "src/module.py").write_text("def live(): pass\n")
    path = write_card(tmp_path, "broken", anchors=["src/module.py:gone", "src/absent.py:run"])
    path.write_text(path.read_text().replace("status: active", "status: active\nguard_test: tests/test_gone.py"))
    result = c.project_task_compound_context(spec, task, now=NOW)
    assert result["omitted_reason"] == "broken_anchor" and not result["lessons"] and not result["holdout"]
    drift, = c.collect_compound_signals(db, spec, now=NOW)["card_drift"]["broken_anchor_cards"]
    assert drift["status"] == "paused" and drift["missing_guard_test"] == "tests/test_gone.py"
    assert drift["missing_anchor_files"] == ["src/absent.py:run"] and drift["missing_symbols"] == ["src/module.py:gone"]
    tidy = c.create_compound_curate_task(db, spec, now=NOW)
    description = TaskBoard(db).read_task_text("demo", tidy["task_id"], "description")["text"]
    assert all(anchor in description for anchor in ("tests/test_gone.py", "src/module.py:gone", "src/absent.py:run"))
    path.write_text(path.read_text().replace("src/module.py:gone", "src/module.py:live").replace(', "src/absent.py:run"', ""))
    assert c.project_task_compound_context(spec, task, now=NOW)["omitted_reason"] == "broken_anchor"
    path.write_text(path.read_text().replace("guard_test: tests/test_gone.py\n", ""))
    assert c.project_task_compound_context(spec, task, now=NOW)["holdout"]
    assert not c.project_task_compound_context(spec, replace(task, owned_paths=("docs/guide.md",)), now=NOW)["holdout"]


def test_card_specific_first_exposure_survives_edits_and_later_reads(db, tmp_path):
    spec = project(tmp_path)
    for cid in ("a", "b"):
        write_card(tmp_path, cid)
    board = TaskBoard(db)
    board.add_task("demo", TaskSpec("work", "Work", context={"review_reject_count": 1}), now=NOW)
    def inject(ids, versions, at):
        c.record_compound_injection_receipt(db, "demo", "work", card_ids=ids, card_versions=versions, now=at)
    inject(["a"], {"a": "v1"}, NOW + 1)
    db.append_audit(project_id="demo", entity_id="work", entity_type="task", action="task.rework",
                    actor="tester", diff={}, now=NOW + 2)
    inject(["a", "b"], {"a": "v2", "b": "v3"}, NOW + 3)
    board.update_task_context("demo", "work", {"unrelated": True}, now=NOW + 4)
    exposed = c.load_task_receipts(db, "demo", ["work"])["work"]["exposures"]
    assert exposed == {"a": {"first_injected_at": NOW + 1, "card_version": "v1"},
                       "b": {"first_injected_at": NOW + 3, "card_version": "v3"}}
    metrics = c.collect_compound_signals(db, spec, now=NOW + 5)["roi_summary"]["card_metrics"]
    assert [metrics[cid]["rework_after_inject_30d"] for cid in ("a", "b")] == [1, 0]
    assert not c.evaluate_compound_triggers({"roi_summary": {"low_effectiveness_cards": ["a", "b"]}},
                                            spec.config, now=NOW)["due"]
