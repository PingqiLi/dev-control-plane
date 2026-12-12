"""Author checks use declared scenarios, not guessed prose or runnable card commands."""
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
import json
import subprocess
from urllib.parse import parse_qsl

import pytest

from dcp.core import StateDB, TaskSpec
from dcp.core.projects import ProjectSpec
from dcp.core.tasks.author_packet import read_author_packet
from dcp.pipeline.compound import project_task_compound_context
from dcp.server import ControlPlaneApp


@pytest.fixture
def project(tmp_path):
    with closing(StateDB(tmp_path / "state.db")) as db:
        app = ControlPlaneApp(db)
        spec = ProjectSpec.from_dict({
            "project": {"id": "demo"},
            "verify": {"repo_path": str(tmp_path), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]},
            "compound": {"enabled": True, "inject_author": True, "max_injected_cards": 2, "max_injected_bytes": 1800},
        })
        app.projects.register(spec)
        for path in ("src/one.py", "src/two.py", "tests/test_parser.py"):
            file = tmp_path / path
            file.parent.mkdir(exist_ok=True)
            file.write_text("def test_parser(): pass\n")
        task = app.tasks.add_task("demo", TaskSpec("T-1", "Parse", owned_paths=("src/one.py", "src/two.py")))
        yield app, spec, task


def write_card(repo, key="a", *, path="src/one.py", mechanism="Loses empty input",
               guard="tests/test_parser.py", structured=True, status="active"):
    directory = repo / "docs/solutions"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{key}.md"
    scenario = "trigger: Submit an empty value\nexpected: Record the validation error\n" if structured else ""
    target.write_text(
        f"---\nid: {key}\nstatus: {status}\nmechanism: {json.dumps(mechanism)}\ncheck: Confirm the response\n"
        f"applies_to_paths: [{path}]\nverified_at: {datetime.now(UTC).date()}\n{scenario}"
        + (f"guard_test: {json.dumps(guard)}\n" if guard else "")
        + "---\n$(touch CARD_COMMAND)\n"
    )
    return target


def test_distinct_scenarios_and_stable_references_across_scope_and_revision(project, tmp_path):
    app, spec, task = project
    path = write_card(tmp_path)
    write_card(tmp_path, "b", mechanism="LOSES  empty input", path="src/two.py")
    write_card(tmp_path, "c", mechanism="Missing retry", path="src/two.py")
    data = project_task_compound_context(spec, task)
    assert data["matched_card_ids"] == ["a", "c"] and data["more_cards"] == []
    one, two = data["lessons"]
    assert one["trigger"] == "Submit an empty value" and one["expected"] == "Record the validation error"
    assert one["verification"] == "test_reference" and one["guard_test"] == "tests/test_parser.py"
    assert one["check_ref"] != two["check_ref"]
    assert one["matched_paths"] == ["src/one.py"]
    assert data["mounts"][0]["check_ref"] == one["check_ref"]
    assert one["card_version"] == data["card_versions"]["a"]
    scope = project_task_compound_context(spec, replace(task, owned_paths=("src/two.py",)))
    assert scope["lessons"][0]["check_ref"] == one["check_ref"]
    assert all(item["matched_paths"] == ["src/two.py"] for item in scope["lessons"])
    path.write_text(path.read_text().replace("Confirm the response", "Verify the response and log"))
    changed = project_task_compound_context(spec, task)["lessons"][0]
    assert changed["check_ref"] == one["check_ref"] and changed["card_version"] != one["card_version"]
    assert app.tasks.get("demo", task.task_id) == task


def test_authors_share_one_projection_with_no_added_ac(project, tmp_path):
    app, spec, task = project
    write_card(tmp_path, structured=False)
    def request(method, url):
        path, _, query = url.partition("?")
        return app.dispatch(method, path, query=dict(parse_qsl(query))).body
    packet = read_author_packet(request, "demo", task.task_id)
    item, = packet["compound_lessons"]
    assert item["verification"] == "manual" and "trigger" not in item and "expected" not in item
    assert item["check"] == "Confirm the response"
    assert packet["acceptance_criteria"] == list(task.acceptance)
    assert [item] == app.dispatch("GET", "/v1/projects/demo/tasks/T-1/context",
                                  query={"view": "author"}).body["context"]["compound_lessons"]
    assert "compound_lessons" not in app.dispatch("GET", "/v1/projects/demo/tasks/T-1/context").body["context"]
    assert app.tasks.get("demo", task.task_id) == task


@pytest.mark.parametrize("guard", ["tests/missing.py", "../outside.py", "/tmp/missing.py", "tests/test_parser.py; touch BAD",
                                   "tests/test_parser.py && false", "tests/linked.py", "tests/$(touch BAD).py"])
def test_untrusted_guards_are_not_test_references(project, tmp_path, guard):
    _, spec, task = project
    outside = tmp_path.parent / (tmp_path.name + ".outside")
    outside.write_text("not a test")
    (tmp_path / "tests/linked.py").symlink_to(outside)
    (tmp_path / "tests/$(touch BAD).py").touch()
    write_card(tmp_path, guard=guard)
    projection = project_task_compound_context(spec, task)
    assert not projection["lessons"] and not projection["more_cards"]
    assert not (tmp_path / "BAD").exists()


def test_git_symlink_is_not_a_guard(project, tmp_path):
    _, spec, task = project
    (tmp_path / "tests/symlink.py").symlink_to("test_parser.py")
    write_card(tmp_path, guard="tests/symlink.py")
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True, timeout=5)
    git("init", "-q")
    git("add", "tests", "docs", "src")
    git("-c", "user.name=test", "-c", "user.email=t@test.example", "commit", "-m", "fixture")
    assert not project_task_compound_context(spec, task)["lessons"]


def test_budget_and_holdout_hide_all_advisory_data(project, tmp_path):
    _, spec, task = project
    write_card(tmp_path)
    write_card(tmp_path, "b", path="src/two.py", mechanism="different")
    for budget in (120, 300, 700, 1600):
        spec.config["compound"]["max_injected_bytes"] = budget
        data = project_task_compound_context(spec, task)
        assert len(json.dumps(data["lessons"], ensure_ascii=False, separators=(",", ":")).encode()) <= budget
        assert len(data["lessons"]) <= 2
        for item in data["lessons"]:
            assert ("trigger" in item) == ("expected" in item)
            if item.get("verification") == "test_reference":
                assert item["guard_test"] and item["trigger"]
    spec.config["compound"]["holdout_pct"] = 50
    held = project_task_compound_context(spec, task)
    assert held["holdout"] and not held["lessons"] and not held["more_cards"] and not held.get("mounts")
    spec.config["compound"]["enabled"] = False
    assert not project_task_compound_context(spec, task)["lessons"]

@pytest.mark.parametrize("change", ["expired", "closed", "missing_anchor"])
def test_inapplicable_checks_are_not_projected(project, tmp_path, change):
    _, spec, task = project
    path = write_card(tmp_path)
    field = {"expired": "expires_at: 2000-01-01", "closed": "status: draft",
             "missing_anchor": "code_anchors: [src/one.py:absent]"}[change]
    path.write_text(path.read_text().replace("status: active", field if change == "closed" else field + "\nstatus: active"))
    data = project_task_compound_context(spec, task)
    assert not data["lessons"] and not data["more_cards"] and not data.get("mounts")
