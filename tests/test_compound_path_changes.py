"""Opening, candidate presentation, simulation and delivery are separate facts."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from types import SimpleNamespace

import pytest

from dcp.core import StateDB, TaskSpec
from dcp.core.tasks.path_inputs import candidate_paths, reserved_paths
from dcp.pipeline.compound import build_compound_distill_dossier, load_task_receipts, project_task_compound_context
from dcp.server import ControlPlaneApp, WorkerPool
from dcp.server.routers.compound import present_candidate_compound
from test_compound_author_checks import write_card
from test_compound_domain_map import setup_repo, spec
from test_land_fencing import _git, _init_bare_and_work, _push_branch_commit
from test_land_owned_paths_preflight import _claimed_task, _land

ENTRY = "app/api/run.py"
SECOND = "web/export.py"
THIRD = "web/import.py"
ROUTE = "/v1/projects/demo/tasks/T-1/context"


@pytest.fixture
def example(tmp_path):
    repo = tmp_path / "work"
    mapping = setup_repo(repo)
    mapping.write_text(mapping.read_text().replace("[]", '["web/"]'))
    (repo / "web").mkdir()
    for name in (SECOND, THIRD):
        (repo / name).write_text("def run(): pass\n")
    write_card(repo, "web", path=SECOND, mechanism="Replay twice", guard=None)
    write_card(repo, "alias", path=SECOND, mechanism="missed input", guard=None)
    write_card(repo, "third", path=THIRD, mechanism="Never imports", guard=None)
    _git(repo, "init", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=t@example.org", "commit", "-m", "seed")
    project = spec(repo)
    project.config["compound"].update(max_injected_cards=2, max_injected_bytes=1800)
    project.config["review"] = {"signoff": {"human_signoff_paths": [ENTRY]}}
    with closing(StateDB(tmp_path / "db")) as db:
        app = ControlPlaneApp(db)
        app.projects.register(project)
        app.tasks.add_task("demo", TaskSpec("T-1", "Do not infer from the title",
                                           acceptance=(f"Check `{ENTRY}`",)))
        task = app.tasks.claim_task("demo", "T-1", owner_thread="author", harness="codex")
        yield app, project, task, repo


def read(app, **query):
    reply = app.dispatch("GET", ROUTE, query=query)
    assert reply.status == 200, reply.body
    return reply.body["context"]


def receipt(db):
    return load_task_receipts(db, "demo", ["T-1"]).get("T-1", {})


def candidate(*paths):
    return candidate_paths(paths, base_sha="a"*40, commit_sha="b"*40, verified=True)


def test_real_empty_plan_context_is_useful_without_side_effects_from_previews(example):
    app, project, task, repo = example
    assert not task.owned_paths and not app.tasks.active_leases("demo")
    simulated = app.dispatch("GET", "/v1/projects/demo/compound/cards", query={"paths": ENTRY})
    assert simulated.body["match"]["basis"] == "simulation"
    assert read(app, full="true")["compound_lessons"][0]["id"] == "demo"
    assert not receipt(app.db)
    ctx = read(app, view="author")
    assert ctx["compound_lessons"][0]["id"] == "demo"
    assert ctx["compound_mount"]["cards"][0]["match_basis"] == "anchor"
    assert ctx["path_domains"]["domains"] == ["svc"]
    assert not ctx["land_checklist"]["human_signoff"]["required"]
    before = receipt(app.db)
    assert before["presentation"]["source"] == "opening"
    assert before["presentation"]["base_sha"] == _git(repo, "rev-parse", "HEAD")
    assert before["presentation"]["mapping_sha256"] == ctx["path_domains"]["sha256"]
    preview = read(app, view="candidate", files=json.dumps([SECOND]))
    assert preview["path_domains"]["domains"] == ["web"]
    assert all(x["id"] != "demo" for x in preview["compound_lessons"])
    assert not read(app, view="candidate", files="[]").get("compound_lessons")
    assert read(app, view="candidate", files=json.dumps([ENTRY]))["candidate_checklist"]["human_signoff"]["required"]
    assert not project_task_compound_context(project, task, path_evidence=reserved_paths(task))["lessons"]
    assert app.tasks.get("demo", "T-1") == task and receipt(app.db) == before
    assert not app.tasks.active_leases("demo")
    legacy = SimpleNamespace(task_id="legacy", owned_paths=[ENTRY], context={}, state="claimed")
    assert project_task_compound_context(project, legacy)["matched_card_ids"] == ["demo"]


def test_candidate_debits_remaining_check_budget_once_across_retries_and_reclaims(example):
    app, project, task, repo = example
    initial = read(app, view="author")
    first = receipt(app.db)["exposures"]["demo"]
    evidence = candidate(ENTRY, SECOND)
    projection = project_task_compound_context(project, task, path_evidence=evidence, previous_receipt=receipt(app.db))
    assert projection["matched_card_ids"] == ["web"] and not projection["more_cards"]
    assert projection["lessons"][0]["check_ref"] != initial["compound_lessons"][0]["check_ref"]
    assert set(receipt(app.db)["exposures"]) == {"demo"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: present_candidate_compound(app.db, project, task, evidence), range(2)))
    delta, = [x for x in responses if x]
    assert [c["id"] for c in delta["compound_lessons"]] == ["web"]
    assert task.claim_token not in json.dumps(delta)
    after = receipt(app.db)
    assert after["exposures"]["demo"] == first
    assert after["exposures"]["web"]["presentation"]["commit_sha"] == "b"*40
    assert set(after["session"]["cards"]) == {"demo", "web"}
    assert not present_candidate_compound(app.db, project, task, candidate(THIRD))
    assert not present_candidate_compound(app.db, project, task, candidate(ENTRY))
    assert not present_candidate_compound(app.db, project, task, candidate())
    assert receipt(app.db) == after
    assert read(app, view="author")["compound_lessons"] == initial["compound_lessons"]
    assert set(receipt(app.db)["session"]["cards"]) == {"demo", "web"}
    mapping = repo / ".dcp-domains.toml"
    mapping.write_text(mapping.read_text().replace("svc", "changed"))
    refreshed = read(app, view="author")
    assert refreshed["path_domains"]["domains"] == ["changed"]
    assert receipt(app.db)["exposures"]["demo"] == first
    app.tasks.requeue_task("demo", task.task_id, expected_claim_token=task.claim_token)
    new = app.tasks.claim_task("demo", task.task_id, owner_thread="other", harness="codex")
    old = receipt(app.db)
    assert not present_candidate_compound(app.db, project, task, candidate(THIRD))
    assert receipt(app.db) == old
    assert present_candidate_compound(app.db, project, new, candidate(THIRD))
    assert receipt(app.db)["exposures"]["demo"] == first


def test_uncommitted_observation_must_be_presented_by_a_current_owner(example):
    app, project, task, _ = example
    evidence = candidate_paths([SECOND])
    read(app, view="author")
    initial = receipt(app.db)
    assert not present_candidate_compound(app.db, project, task, evidence)
    assert not present_candidate_compound(app.db, project, task, evidence, observation_rev=3)

    def check(conn, live, rev, paths):
        assert conn.in_transaction and live.claim_token == task.claim_token
        return rev == 3 and paths == (SECOND,)

    for rev in (1, 2, True):
        assert not present_candidate_compound(app.db, project, task, evidence, observation_rev=rev,
                                              validate_observation=check)
    assert not present_candidate_compound(app.db, project, task, candidate_paths([THIRD]), observation_rev=3,
                                          validate_observation=check)
    assert receipt(app.db) == initial
    response = present_candidate_compound(app.db, project, task, evidence, observation_rev=3,
                                          validate_observation=check)
    assert response["compound_lessons"][0]["id"] == "web"
    observed = receipt(app.db)["exposures"]["web"]["presentation"]
    assert observed["source"] == "observation" and observed["observation_rev"] == 3 and not observed["verified"]
    assert task.claim_token not in json.dumps(receipt(app.db))


@pytest.mark.parametrize("case", ["holdout", "bytes", "disabled", "withdrawn", "expired", "broken", "new_spec"])
def test_no_extra_disclosure_on_exhaustion_or_withdrawal(example, case):
    app, project, task, repo = example
    if case == "holdout":
        project.config["compound"]["holdout_pct"] = 50
        app.projects.update_config(project)
    read(app, view="author")
    initial = receipt(app.db)
    if case == "bytes":
        project.config["compound"]["max_injected_bytes"] = initial["session"]["cards"]["demo"]["bytes"] + 10
    elif case == "disabled":
        project.config["compound"]["inject_author"] = False
    elif case == "expired":
        card = repo / "docs/solutions/web.md"
        card.write_text(card.read_text().replace("status: active", "status: active\nexpires_at: 2000-01-01"))
    elif case == "broken":
        card = repo / "docs/solutions/web.md"
        card.write_text(card.read_text().replace("status: active", "status: active\ncode_anchors: [web/export.py:missing]"))
    elif case == "new_spec":
        app.tasks.update_task("demo", task.task_id, title="changed", reason="edited")
    elif case == "holdout":
        assert initial["holdout"] and not initial["exposures"]
        project.config["compound"]["holdout_pct"] = 0
    evidence = candidate(ENTRY if case == "withdrawn" else SECOND)
    assert not present_candidate_compound(app.db, project, task, evidence)
    assert receipt(app.db) == initial


def test_delivered_dossier_uses_the_settled_tree_even_when_summary_is_capped(tmp_path):
    bare, work, base = _init_bare_and_work(tmp_path)
    files = {f"src/impl/{i}.py": f"x={i}\n" for i in range(70)}
    head = _push_branch_commit(work, base, "candidate", files, "many files")
    app, task = _claimed_task(tmp_path, bare, ("src/impl",))
    submission = _land(app, task, head)
    assert submission.status == 202
    assert WorkerPool(app).run_once(run_maintenance=False)
    assert app.ops.get("demo", submission.body["operation"]["operation_id"]).state == "succeeded"
    app.tasks.add_task("demo", TaskSpec("OTHER", "No proof", owned_paths=("docs/plan.md",)))
    app.tasks.complete_task("demo", "OTHER", summary={"commit_sha": head, "changed_files_complete": True,
                                                     "changed_files": ["invalid/manual.py"]})
    data = build_compound_distill_dossier(app.db, app.projects.get("demo").spec, mode="slow", dry_run=True)
    cases = {item["root_task_id"]: item for item in data["cases"]}
    assert cases["T"]["path_basis"] == "delivery"
    assert cases["T"]["planned_paths"] == ["src/impl"]
    assert set(cases["T"]["owned_paths"]).issubset(files) and cases["T"]["omitted_paths"] == 62
    assert cases["OTHER"]["path_basis"] == "unknown" and cases["OTHER"]["owned_paths"] == []
    assert cases["OTHER"]["planned_paths"] == ["docs/plan.md"]
