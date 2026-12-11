"""Exercise compound HTTP contracts against the real registry, TaskBoard and audit log."""

from dataclasses import replace
from datetime import UTC, datetime
import json
from types import SimpleNamespace

import pytest

from dcp.core import StateDB, TaskSpec
from dcp.core.auth import Authenticator
from dcp.core.projects import ProjectSpec
from dcp.core.schema import sha256_json
from dcp.pipeline.compound import load_compound_state
from dcp.server import ControlPlaneApp
from dcp.server.routers import compound
from dcp.server.routers.acceptance import CANDIDATE_FIELDS, _pre_land_fingerprint
from dcp.server.proxy_access import TrustedProxyConfig


OWNED_PATH = "src/pkg/parser.py"
REPORT = {"mode": "fast", "summary": "Reviewed", "proposals": [], "retire_candidates": []}


@pytest.fixture
def app(tmp_path):
    db = StateDB(tmp_path / "state.db")
    app = ControlPlaneApp(db)
    app.projects.register(ProjectSpec.from_dict({
        "project": {"id": "demo"},
        "verify": {"repo_path": str(tmp_path), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]},
        "review": {
            "post_land": {"path_rubrics": {"src/pkg": "Check inputs"}},
            "pre_land": {"mode": "gated"},
        },
    }))
    yield app
    db.close()


def configure(app, **settings):
    spec = app.projects.get("demo").spec
    app.projects.update_config(replace(spec, config={**spec.config, "compound": settings}))


def write_card(tmp_path, card_id="parser", *, check="Exercise empty input", verified=None):
    target = tmp_path / OWNED_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        target.write_text("def parse(x):\n    return x\n", encoding="utf-8")
    directory = tmp_path / "docs/solutions"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{card_id}.md"
    path.write_text(
        f"---\nid: {card_id}\nstatus: active\nmechanism: Validate the parser\ncheck: {check}\n"
        f"applies_to_paths: [{OWNED_PATH}]\nverified_at: {verified or datetime.now(UTC).date()}\n"
        "---\nPrivate card body\n", encoding="utf-8",
    )


def request(app, method, path, *, status=200, **kwargs):
    response = app.dispatch(method, f"/v1/projects/demo/{path}", **kwargs)
    assert response.status == status, response.body
    return response.body


def context(app, tid="T-1", **query):
    return request(app, "GET", f"tasks/{tid}/context", query=query)["context"]


def add_event(app, *, action="example", conn=None):
    return app.db.append_audit(project_id="demo", entity_type="task", entity_id="T-1",
                               action=action, actor="tester", conn=conn)


def test_audit_cursor_preserves_legacy_and_pages_all_events(app):
    ids = [add_event(app) for _ in range(5)]
    legacy = request(app, "GET", "audit")
    assert set(legacy) == {"audit"}
    assert [r["audit_id"] for r in legacy["audit"]] == ids[::-1]
    assert request(app, "GET", "audit", query={"after_seq": ""}) == legacy

    cursor = 0
    for offset in range(0, 8, 2):  # Includes the empty page after the final event.
        page = request(app, "GET", "audit", query={"after_seq": str(cursor), "limit": "2"})
        expected = ids[offset:offset + 2]
        assert [r["audit_id"] for r in page["audit"]] == expected
        assert page["has_more"] is (offset + 2 < len(ids))
        assert page["after_seq"] == cursor
        assert page["next_after_seq"] == (expected[-1] if expected else cursor)
        cursor = page["next_after_seq"]

    beyond_last = 2**63
    page = request(app, "GET", "audit", query={"after_seq": str(beyond_last)})
    assert page == {"audit": [], "after_seq": beyond_last, "has_more": False, "next_after_seq": beyond_last}


@pytest.mark.parametrize(("key", "value"), [
    ("after_seq", "-1"), ("after_seq", "abc"), ("after_seq", "0.5"),
    ("limit", "abc"), ("limit", "1.5"), ("limit", "1_0"),
])
def test_invalid_audit_cursor_parameters(app, key, value):
    body = request(app, "GET", "audit", query={"after_seq": "0", key: value}, status=400)
    assert body["message"] == ("after_seq must be a non-negative integer" if key == "after_seq"
                               else "limit must be an integer")


def test_audit_cursor_peek_honors_filters_at_page_cap(app):
    with app.db.write() as conn:
        ids = [add_event(app, conn=conn) for _ in range(500)]
        add_event(app, conn=conn, action="unrelated")
    query = {"after_seq": "0", "limit": "600", "action": "example", "entity_type": "task", "entity_id": "T-1"}
    page = request(app, "GET", "audit", query=query)
    assert [r["audit_id"] for r in page["audit"]] == ids
    assert page["has_more"] is False
    last = add_event(app)
    page = request(app, "GET", "audit", query=query)
    assert page["has_more"] is True and page["next_after_seq"] == ids[-1]
    tail = request(app, "GET", "audit", query={**query, "after_seq": str(page["next_after_seq"])})
    assert [r["audit_id"] for r in tail["audit"]] == [last]
    assert tail["has_more"] is False
    first = request(app, "GET", "audit", query={**query, "limit": "-2"})
    assert [r["audit_id"] for r in first["audit"]] == ids[:1] and first["has_more"] is True


def test_projection_requires_effective_author_view(app, tmp_path, monkeypatch):
    write_card(tmp_path)
    app.tasks.add_task("demo", TaskSpec("T-1", "Parser", owned_paths=(OWNED_PATH,)))

    def unexpected_projection(*args, **kwargs):
        pytest.fail("ineligible request invoked compound projection")

    monkeypatch.setattr(compound, "project_task_compound_context", unexpected_projection)
    monkeypatch.setattr(compound, "record_compound_injection_receipt", unexpected_projection)
    assert "compound_lessons" not in context(app, view="author")
    for settings in ({"enabled": False, "inject_author": True}, {"enabled": True, "inject_author": False}):
        configure(app, **settings)
        assert "compound_lessons" not in context(app, view="author")
    configure(app, enabled=True, inject_author=True)
    assert "compound_lessons" not in context(app)
    monkeypatch.undo()
    for flag in ("1", "true"):
        assert context(app, view="author", full=flag)["compound_lessons"] == context(app, view="author")["compound_lessons"]


def test_author_projection_budget_holdout_and_no_match(app, tmp_path):
    verified = datetime.now(UTC).date()
    write_card(tmp_path, "first", check="界" * 400, verified=verified)
    write_card(tmp_path, "second", verified=verified)
    app.tasks.add_task("demo", TaskSpec("T-1", "Parser", owned_paths=(OWNED_PATH,)))
    app.tasks.add_task("demo", TaskSpec("T-2", "Other", owned_paths=("src/other.py",)))
    configure(app, enabled=True, inject_author=True)
    lessons = context(app, view="author")["compound_lessons"]
    assert [lesson["id"] for lesson in lessons] == ["first"]
    assert len(json.dumps(lessons, ensure_ascii=False, separators=(",", ":")).encode()) <= 800
    assert "compound_lessons" not in context(app, "T-2", view="author")
    configure(app, enabled=True, inject_author=True, holdout_pct=50)  # T-1 is in bucket 9.
    assert "compound_lessons" not in context(app, view="author")


def test_author_projection_excludes_existing_rubrics_and_findings(app, tmp_path):
    write_card(tmp_path, "known-rubric")
    write_card(tmp_path, "known-finding")
    spec = app.projects.get("demo").spec
    spec.config["review"]["post_land"]["path_rubrics"]["src/pkg"] = "See known-rubric"
    app.projects.update_config(spec)
    app.tasks.add_task("demo", TaskSpec("T-1", "Parser", owned_paths=(OWNED_PATH,),
                                       context={"locked_rework_findings": [{"detail": "See known-finding"}]}))
    configure(app, enabled=True, inject_author=True)
    ctx = context(app, view="author")
    assert ctx["matched_rubrics"] and ctx["open_findings"]
    assert "compound_lessons" not in ctx
    assert app.db.kv_get("demo", "compound", "telemetry") is None


def test_author_context_progressively_discloses_overflow(app, tmp_path):
    app.tasks.add_task("demo", TaskSpec("T-1", "Parser", owned_paths=(OWNED_PATH,)))
    settings = dict(enabled=True, inject_author=True, max_injected_cards=2, max_overflow_pointers=2)
    configure(app, **settings)
    for cid in ("card-a", "card-b"):
        write_card(tmp_path, cid)
    ctx = context(app, view="author")
    assert [lesson["id"] for lesson in ctx["compound_lessons"]] == ["card-a", "card-b"]
    assert "compound_more_cards" not in ctx

    for cid in ("card-c", "card-d"):
        write_card(tmp_path, cid)
    for budget, expected_ids in [(350, ["card-c", "card-d"]), (100, ["card-c"])]:
        configure(app, **settings, max_overflow_bytes=budget)
        ctx = context(app, view="author")
        assert [lesson["id"] for lesson in ctx["compound_lessons"]] == ["card-a", "card-b"]
        pointers = ctx["compound_more_cards"]
        assert [pointer["id"] for pointer in pointers] == expected_ids
        assert len(json.dumps(pointers, ensure_ascii=False, separators=(",", ":")).encode()) <= budget
    configure(app, **(settings | {"max_overflow_pointers": 0}))
    assert "compound_more_cards" not in context(app, view="author")
    configure(app, **(settings | {"enabled": False}))
    assert "compound_more_cards" not in context(app, view="author")


@pytest.mark.parametrize("holdout", [False, True])
def test_author_context_records_telemetry_once(app, tmp_path, holdout):
    configure(app, enabled=True, inject_author=True, holdout_pct=50 if holdout else 0)
    write_card(tmp_path, "card-a")
    write_card(tmp_path, "card-b")
    app.tasks.add_task("demo", TaskSpec("T-1", "Parser", owned_paths=(OWNED_PATH,)))
    app.tasks.claim_task("demo", "T-1", owner_thread="author", harness="codex")

    ctx = context(app, view="author")
    assert ("compound_lessons" in ctx) is not holdout
    assert ("compound_more_cards" in ctx) is not holdout
    row = app.db.kv_get("demo", "compound", "telemetry")
    receipt = row[1]["receipts"]["T-1"]
    assert receipt["holdout"] is holdout
    assert receipt["card_ids"] == ([] if holdout else ["card-a"])
    assert context(app, view="author") == ctx
    assert app.db.kv_get("demo", "compound", "telemetry") == row


def test_telemetry_write_failure_preserves_author_context(app, tmp_path, monkeypatch):
    configure(app, enabled=True, inject_author=True)
    write_card(tmp_path)
    app.tasks.add_task("demo", TaskSpec("T-1", "Parser", owned_paths=(OWNED_PATH,)))
    app.tasks.claim_task("demo", "T-1", owner_thread="author", harness="codex")
    attempts = []

    def failed_write(conn, pid, namespace, key, *args, **kwargs):
        attempts.append((pid, namespace, key))
        raise RuntimeError("telemetry write failed")

    monkeypatch.setattr(app.db, "kv_cas_put_in_tx", failed_write)
    assert context(app, view="author")["compound_lessons"][0]["id"] == "parser"
    assert attempts == [("demo", "compound", "telemetry")]


def test_card_changes_and_toggles_preserve_task_and_pre_land_fingerprint(app, tmp_path):
    write_card(tmp_path)
    write_card(tmp_path, "spare")
    app.tasks.add_task("demo", TaskSpec("T-1", "Parser", owned_paths=(OWNED_PATH,)))
    task = app.tasks.get("demo", "T-1")
    spec = app.projects.get("demo").spec
    op = SimpleNamespace(payload={k: f"candidate-{k}" for k in CANDIDATE_FIELDS}, authority={})
    fingerprint = _pre_land_fingerprint(spec, task, op)
    baseline = context(app, view="author")

    for enabled, check in [(True, "Exercise empty input"), (True, "Exercise a changed boundary"), (False, None)]:
        configure(app, enabled=enabled, inject_author=True)
        if check:
            write_card(tmp_path, check=check)
        ctx = context(app, view="author")
        if enabled:
            assert ctx.pop("compound_mount")["cards"][0]["check"] == check
            assert ctx.pop("compound_lessons")[0]["check"] == check
            assert [p["id"] for p in ctx.pop("compound_more_cards")] == ["spare"]
        assert ctx == baseline
        current_task = app.tasks.get("demo", "T-1")
        current_spec = app.projects.get("demo").spec
        assert current_task == task
        assert current_spec.config["review"]["post_land"] == spec.config["review"]["post_land"]
        assert _pre_land_fingerprint(current_spec, current_task, op) == fingerprint


def test_compound_endpoints_from_collection_to_receipt(app, tmp_path):
    def call(method, endpoint, **kwargs):
        return request(app, method, "compound/" + endpoint, **kwargs)

    write_card(tmp_path)
    write_card(tmp_path, "old", verified="2000-01-01")
    (tmp_path / "docs/solutions/invalid.md").write_text("no frontmatter")
    assert call("GET", "status")["enabled"] is False
    assert call("GET", "cards")["enabled"] is False
    call("POST", "collect", status=409)
    call("GET", "dossier", status=409)
    configure(app, enabled=True)
    call("POST", "collect", status=409)
    call("GET", "dossier", status=409)
    assert load_compound_state(app.db, "demo")[0] == 0

    configure(app, enabled=True, collect=True, distill=True)
    status = call("GET", "status")
    assert status["enabled"] is True
    cards = call("GET", "cards")
    assert cards["effective"] == status["effective"] == {
        "collect": True, "distill": True, "inject_author": False, "inject_review": False,
    }
    assert cards["source"] == "worktree" and cards["tree_oid"] is None and cards["error"] is None
    assert cards["project_id"] == "demo" and cards["solutions_dir"] == "docs/solutions"
    assert {c["card_id"]: c["expired"] for c in cards["cards"]} == {"parser": False, "old": True}
    assert [c["path"] for c in cards["invalid_cards"]] == ["docs/solutions/invalid.md"]
    assert "match" not in cards and "query_paths" not in cards
    trial = call("GET", "cards", query={"paths": f" {OWNED_PATH}, , docs/guide.md "})
    assert trial["query_paths"] == [OWNED_PATH, "docs/guide.md"]
    assert trial["match"]["matched_card_ids"] == ["parser"]

    app.tasks.add_task("demo", TaskSpec("T-1", "Parser", owned_paths=(OWNED_PATH,),
                                       context={"private_note": "Private task context"}))
    event_id = add_event(app, action="review_rejected")
    collected = call("POST", "collect")
    assert collected["cursor_audit_seq"] == event_id > status["cursor_audit_seq"]
    assert call("GET", "status")["cursor_audit_seq"] == event_id
    assert call("POST", "collect")["new_audit_events"] == 0
    dossier = call("GET", "dossier", query={"mode": " FAST "})
    assert dossier["mode"] == "fast" and dossier["cases"][0]["task_ids"] == ["T-1"]
    assert set(dossier["cases"][0]) == {
        "root_task_id", "task_ids", "summary", "owned_paths", "signals", "has_rejection", "has_decision",
    }
    assert "Private task context" not in json.dumps(dossier) and "Private card body" not in json.dumps(dossier)
    digest = dossier.pop("dossier_sha256")
    dossier.pop("triggers")
    assert sha256_json(dossier) == digest
    receipt = call("POST", "runs", raw_body=json.dumps({"report": REPORT, "mode": "fast",
                                                        "dossier_sha256": digest}).encode())
    assert receipt["dossier_sha256"] == digest
    assert call("GET", "status")["recent_runs"][0]["run_id"] == receipt["run_id"]
    audit = app.db.list_audit("demo", entity_type="compound", action="distill_recorded")
    assert len(audit) == 1 and audit[0]["entity_id"] == receipt["run_id"]
    assert audit[0]["actor"] == "local" and audit[0]["diff"] == receipt


def test_inflight_dossier_survives_polling_and_consumption_keeps_only_the_receipt(app, monkeypatch):
    from dcp.pipeline.compound import cadence

    now = 1700000000
    monkeypatch.setattr(cadence, "time", SimpleNamespace(time=lambda: now))
    configure(app, enabled=True, collect=True, distill=True)
    app.tasks.add_task("demo", TaskSpec("T-1", "Case", context={"review_reject_count": 1}))
    request(app, "POST", "compound/collect")
    first = request(app, "GET", "compound/dossier", query={"mode": "slow"})
    digest = first["dossier_sha256"]
    assert first["cases"][0]["task_ids"] == ["T-1"]
    for elapsed in range(1, 71):
        now += 1
        dossier = request(app, "GET", "compound/dossier", query={"mode": "slow"})
        assert dossier["triggers"]["slow"]["elapsed_seconds"] == elapsed
        assert dossier["dossier_sha256"] == digest
    batches = lambda: app.db.kv_get("demo", "compound", "batches")[1]
    assert [b["digest"] for b in batches()] == [digest]
    other = request(app, "GET", "compound/dossier", query={"mode": "fast"})["dossier_sha256"]
    raw = json.dumps({"report": REPORT | {"mode": "slow"}, "dossier_sha256": digest}).encode()
    receipt = request(app, "POST", "compound/runs", raw_body=raw)
    assert [b["digest"] for b in batches()] == [other]
    assert app.db.kv_get("demo", "compound.run_receipts", digest)[1] == receipt
    assert request(app, "POST", "compound/runs", raw_body=raw) == receipt
    assert len(app.db.list_audit("demo", action="distill_recorded")) == 1


def test_run_reloads_project_after_parsing(app, monkeypatch):
    configure(app, enabled=True, distill=True)
    dossier = request(app, "GET", "compound/dossier")
    parse = compound.loads_strict_json

    def toggle_while_parsing(raw):
        body = parse(raw)
        configure(app, enabled=False, distill=True)
        return body

    before = load_compound_state(app.db, "demo")
    monkeypatch.setattr(compound, "loads_strict_json", toggle_while_parsing)
    request(app, "POST", "compound/runs", status=409,
            raw_body=json.dumps({"report": REPORT, "dossier_sha256": dossier["dossier_sha256"]}).encode())
    assert load_compound_state(app.db, "demo") == before
    assert not app.db.list_audit("demo", entity_type="compound")


@pytest.mark.parametrize("raw", [
    b'[]', b'{}', b'{"report":[]}', b'{"report":{}}',
    ('{"report":{}, "report":' + json.dumps(REPORT) + '}').encode(),
    json.dumps({"report": REPORT, "mode": 1}).encode(),
    json.dumps({"report": REPORT, "dossier_sha256": False}).encode(),
    json.dumps({"report": REPORT, "extra": 1}).encode(),
    b'{"report":',
])
def test_run_rejects_invalid_json_envelope_and_report(app, raw):
    configure(app, enabled=True, distill=True)
    request(app, "POST", "compound/runs", raw_body=raw, status=400)
    assert load_compound_state(app.db, "demo")[0] == 0
    assert not app.db.list_audit("demo", entity_type="compound")


def configure_auth(app, scopes):
    tokens = {name: f"test-token-for-{name}" for name in scopes}
    app.auth = Authenticator.from_dict({"principals": [
        {"name": name, "projects": ["demo"], "scopes": [scope], "token_env": name.upper()}
        for name, scope in scopes.items()
    ]}, environ={name.upper(): token for name, token in tokens.items()})
    return tokens


def test_compound_scopes_and_audit_actor(app):
    tokens = configure_auth(app, {"reader": "tasks:read", "collector": "tasks:write", "recorder": "projects:write"})
    configure(app, enabled=True, collect=True, distill=True)

    def call(name, method, endpoint, **kwargs):
        return request(app, method, "compound/" + endpoint,
                       headers={"Authorization": f"Bearer {tokens[name]}"}, **kwargs)

    for endpoint in ("status", "cards", "dossier"):
        call("reader", "GET", endpoint)
        call("collector", "GET", endpoint, status=403)
    call("reader", "POST", "collect", status=403)
    call("collector", "POST", "collect")
    raw = json.dumps({"report": REPORT, "mode": None, "dossier_sha256": None}).encode()
    for name in ("reader", "collector"):
        call(name, "POST", "runs", raw_body=raw, status=403)
    receipt = call("recorder", "POST", "runs", raw_body=raw)
    [audit] = app.db.list_audit("demo", entity_type="compound")
    assert audit["actor"] == "recorder" and audit["entity_id"] == receipt["run_id"]


@pytest.mark.parametrize("prefix", ["/v1", "/ui/api"])
def test_compound_governance_lifecycle(app, prefix):
    configure(app, enabled=True, distill=True, max_open_governance_tasks=0)
    proposals = [
        {"kind": kind, "title": title, "plain_summary": "Prevent recurring parser edge-case failures.",
         "target_paths": [OWNED_PATH], "mechanism": "Validate input",
         "check": "Exercise empty input", "evidence_tasks": ["T-1"], "rationale": "Repeated parser failure"}
        for kind, title in [("guard_test", "Add parser regression"), ("process_fix", "Change process"),
                            ("solution_card", "Document parser check")]
    ]
    app.tasks.add_task("demo", TaskSpec("T-1", "Source case"))
    configure(app, enabled=True, collect=True, distill=True, max_open_governance_tasks=0)
    add_event(app, action="review_rejected")
    request(app, "POST", "compound/collect")
    digest = request(app, "GET", "compound/dossier", query={"mode": "fast"})["dossier_sha256"]
    request(app, "POST", "compound/runs", raw_body=json.dumps({
        "dossier_sha256": digest, "report": REPORT | {"proposals": proposals},
    }).encode())
    pending = request(app, "GET", "compound/status")["pending_proposals"]
    ids = {p["kind"]: p["proposal_id"] for p in pending}
    adopt = f"proposals/{ids['guard_test']}/adopt"
    dismiss = f"proposals/{ids['process_fix']}/dismiss"

    tokens = configure_auth(app, {"reader": "tasks:read", "writer": "tasks:write"})
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {tokens['reader']}"}

    def post(endpoint, raw=b"", status=200):
        response = app.dispatch("POST", f"{prefix}/projects/demo/compound/{endpoint}", headers=headers,
                                raw_body=raw, client_host="127.0.0.1")
        assert response.status == status, response.body
        if prefix == "/ui/api" and status == 200:
            assert response.headers["Cache-Control"] == "no-store"
        return response.body

    for endpoint in (adopt, dismiss, "curate"):
        post(endpoint, status=403)
    actor = "writer"
    if prefix == "/ui/api":
        actor = "proxy-user"
        app.proxy_access = TrustedProxyConfig.from_dict({
            "enabled": True, "origin": "https://proxy.test", "allowed_users": [actor],
        })
        headers = {"Content-Type": "application/json", "Host": "proxy.test", "Origin": "https://proxy.test",
                   "X-Forwarded-User": actor}
    else:
        headers["Authorization"] = f"Bearer {tokens[actor]}"

    for action in ("adopt", "dismiss"):
        post(f"proposals/unknown/{action}", status=404)
    for endpoint in (adopt, "curate"):
        assert "budget exhausted" in post(endpoint, b'{"enforce_budget":true}', status=409)["message"]
    adopted = post(adopt)
    reason = "" if prefix == "/v1" else "Covered by the regression test"
    dismissed = post(dismiss, json.dumps({"reason": reason}).encode() if reason else b"")
    assert dismissed == {"proposal_id": ids["process_fix"], "status": "dismissed", "reason": reason}
    curated = post("curate")
    assert curated["bundled_counts"]["solution_cards"] == 1

    for proposal_id in ids.values():
        for action in ("adopt", "dismiss"):
            post(f"proposals/{proposal_id}/{action}", status=409)
    assert "no actionable" in post("curate", status=409)["message"]
    tasks = [t for t in app.tasks.list_tasks("demo") if t.task_id != "T-1"]
    assert {t.task_id for t in tasks} == {adopted["task_id"], curated["task_id"]}
    assert len(tasks) == 2 and all("compound:governance" in t.context["labels"] for t in tasks)
    state = load_compound_state(app.db, "demo")[1]
    saved = {p["kind"]: p for p in state["pending_proposals"]}
    for kind, result in [("guard_test", adopted), ("solution_card", curated)]:
        assert saved[kind]["status"] == "adopted" and saved[kind]["adopted_task_id"] == result["task_id"]
    assert saved["process_fix"]["status"] == "dismissed" and saved["process_fix"]["dismissed_reason"] == reason
    for action in ("proposal_adopted", "proposal_dismissed", "curate_task_created"):
        [audit] = app.db.list_audit("demo", entity_type="compound", action=action)
        assert audit["actor"] == actor


@pytest.mark.parametrize("prefix", ["/v1", "/ui/api"])
@pytest.mark.parametrize("endpoint,invalid_fields", [
    ("proposals/unknown/adopt", [b'{"enforce_budget":1}', b'{"enforce_budget":"false"}', b'{"reason":"ok"}']),
    ("proposals/unknown/dismiss", [b'{"reason":false}', b'{"reason":null}', b'{"enforce_budget":false}']),
    ("curate", [b'{"enforce_budget":0}', b'{"enforce_budget":null}', b'{"reason":"ok"}']),
])
def test_compound_governance_rejects_invalid_body(app, prefix, endpoint, invalid_fields):
    path = f"{prefix}/projects/demo/compound/{endpoint}"
    for raw in [b"null", b"[]", b"{", *invalid_fields]:
        response = app.dispatch("POST", path, raw_body=raw)
        assert response.status == 400, (raw, response.body)
    assert load_compound_state(app.db, "demo")[0] == 0


def test_task_detail_echoes_actual_author_mounts_without_recording_a_ui_exposure(app, tmp_path):
    configure(app, enabled=True, inject_author=True)
    write_card(tmp_path)
    card = tmp_path / "docs/solutions/parser.md"
    card.write_text(card.read_text().replace("Private card body", "# Parser <boundaries>"))
    app.tasks.add_task("demo", TaskSpec("T-1", "Edit parser", owned_paths=(OWNED_PATH,)))
    app.tasks.claim_task("demo", "T-1", owner_thread="author", harness="codex")
    def drawer():
        response = app.dispatch("GET", "/ui/api/projects/demo/tasks/T-1/detail")
        assert response.status == 200
        return response.body["html"]
    assert "本次已自动挂载" not in drawer()
    mount = context(app, view="author")["compound_mount"]
    assert mount["cards"] == [{"id": "parser", "title": "Parser <boundaries>", "matched_paths": [OWNED_PATH],
                               "path": "docs/solutions/parser.md", "check": "Exercise empty input"}]
    receipt = app.db.kv_get("demo", "compound", "telemetry")
    assert len(receipt[1]["receipts"]["T-1"]["exposures"]["parser"]["card_version"]) == 64
    card.unlink()
    html = drawer()
    assert all(text in html for text in (mount["message"], "Parser &lt;boundaries&gt;", OWNED_PATH,
                                         "docs/solutions/parser.md", "Exercise empty input"))
    assert app.db.kv_get("demo", "compound", "telemetry") == receipt
    assert context(app, view="author")["compound_mount"]["count"] == 0
    assert "本次已自动挂载 0 条避坑经验卡" in drawer()


def test_distill_preview_reads_without_freezing_batch(app, monkeypatch):
    configure(app, enabled=True, collect=True, distill=True)
    with monkeypatch.context() as m:
        m.setattr(app.db, "write", lambda: pytest.fail("preview opened a write transaction"))
        preview = request(app, "GET", "compound/dossier", query={"mode": "fast", "dry_run": "true"})
    normal = request(app, "GET", "compound/dossier", query={"mode": "fast"})
    assert normal["dossier_sha256"] == preview["dossier_sha256"]
