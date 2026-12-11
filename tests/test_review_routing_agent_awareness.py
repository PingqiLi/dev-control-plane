"""Author-facing review policy, profile previews and post-rejection label authorization."""

import json

import pytest

from dcp.cli.main import main
from dcp.core import Authenticator, ProjectSpec, StateDB, TaskSpec, ValidationError
from dcp.server import ControlPlaneApp
from dcp.server.routers.acceptance import check_exempt_label_paths_warning, pre_land_config


CHECKLIST = {
    "mode": "scoped_checklist",
    "summary": "Review report totals",
    "focus_checks": ["Reconcile totals"],
    "explicitly_out_of_scope": ["Upstream performance"],
    "blocker_criteria": "Published totals differ from the source",
    "allow_reject_on_major": False,
}
POLICY = {
    "mode": "gated",
    "custom_review_profiles": {"reports": CHECKLIST},
    "profile_routing_rules": [
        {"profile": "reports", "match_path_prefixes": ["docs/reports/"], "match_globs": ["docs/**"],
         "guidance": "Use for published reports."},
        {"profile": "exempt", "match_labels": ["review:exempt", "Archive Notes"]},
    ],
    "exempt_labels": ["archive NOTES", "waived"],
    "exempt_guidance": "Exempt housekeeping artifacts.",
    "non_code_globs": ["notes/**"],
    "production_input_globs": ["inputs/**"],
    "high_impact_path_prefixes": ["protected/"],
    "executable_globs": ["tools/**", "**/*.run"],
}
EXEMPT_LABELS = ["review:exempt", "Archive Notes", "waived"]
TASKS = "/v1/projects/demo/tasks"


def project(policy=None):
    cfg = {"review": {"pre_land": policy}} if policy is not None else {}
    return ProjectSpec.from_dict({"id": "demo", "config": cfg})


@pytest.fixture
def app(tmp_path):
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    app.projects.register(project(POLICY))
    return app


def dispatch(app, method, path, body, actor=None):
    headers = {"Content-Type": "application/json"}
    if actor:
        headers["Authorization"] = f"Bearer secret-token-for-{actor}"
    return app.dispatch(method, path, headers=headers, raw_body=json.dumps(body).encode())


@pytest.mark.parametrize("field", ["exempt_guidance", "guidance"])
@pytest.mark.parametrize("value", [None, 1, "  "])
def test_invalid_guidance(field, value):
    rule = {"profile": "exempt", "match_labels": ["skip"]}
    policy = {field: value} if field == "exempt_guidance" else {"profile_routing_rules": [{**rule, field: value}]}
    with pytest.raises(ValidationError, match=field):
        pre_land_config(project(policy))


def test_guidance_is_optional_and_trimmed():
    rule = {"profile": "exempt", "match_labels": ["skip"]}
    cfg = pre_land_config(project({"profile_routing_rules": [rule]}))
    assert "exempt_guidance" not in cfg and "guidance" not in cfg["profile_routing_rules"][0]
    cfg = pre_land_config(project({"exempt_guidance": " label hint ", "profile_routing_rules": [
        {**rule, "guidance": " rule hint "},
    ]}))
    assert cfg["exempt_guidance"] == "label hint"
    assert cfg["profile_routing_rules"][0]["guidance"] == "rule hint"


def test_guide_exposes_policy_and_commands(app):
    guide = app.dispatch("GET", "/v1/projects/demo/guide").body
    routing, md = guide["review"]["pre_land"], guide["markdown"]
    assert routing == {
        "mode": "gated", "exempt_labels": EXEMPT_LABELS, "exempt_guidance": POLICY["exempt_guidance"],
        "custom_review_profiles": {"reports": CHECKLIST}, "production_input_globs": ["inputs/**"],
        "profile_routing_rules": pre_land_config(project(POLICY))["profile_routing_rules"],
        "non_code_globs": ["notes/**"],
    }
    rules, section = md.split("## Review Profiles & Exemption")
    assert "Review Profiles & Exemption" in rules.split("## Rules")[1]
    section = section.split("## Standard Commands")[0]
    assert section.index("1. `reports`") < section.index("2. `exempt`")
    for phrase in ("(non-code only)", "globs", "labels", "prefixes", "docs/reports/", "docs/**", "notes/**",
                   POLICY["exempt_guidance"], POLICY["profile_routing_rules"][0]["guidance"],
                   CHECKLIST["summary"], *CHECKLIST["focus_checks"], "blocker only", "code_strict",
                   "executable", "protected input", "review rejection", "projects:write", "dcp task add --project demo",
                   "--label review:exempt", "dcp task update --project demo --id <TASK_ID> --add-label 'Archive Notes'"):
        assert phrase in section


def test_policy_free_project_preserves_guide_and_context(tmp_path):
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    app.projects.register(project())
    app.tasks.add_task("demo", TaskSpec("T", "Task"))
    plain = app.dispatch("GET", "/v1/projects/demo/guide").body
    assert plain["review"]["pre_land"]["mode"] == "off" and "Review Profiles & Exemption" not in plain["markdown"]
    app.projects.update_config(project({"mode": "gated", "exempt_guidance": "No labels configured"}))
    expected = {**plain, "review": {**plain["review"], "pre_land": {"mode": "gated"}}}
    assert app.dispatch("GET", "/v1/projects/demo/guide").body == expected
    assert "expected_review_profile" not in app.dispatch("GET", f"{TASKS}/T/context").body["context"]


@pytest.mark.parametrize(("paths", "labels", "profile", "available", "warning"), [
    (["docs/reports/run-1"], [], "reports", True, False),
    (["notes/a.md"], ["Review:Exempt"], "exempt", False, False),
    (["notes/a.md"], [], "artifact_integrity", True, False),
    (["src/app.py"], [], "code_strict", False, False),
    (["notes/a.md", "src/app.py"], ["review:exempt"], "code_strict", False, True),
    (["protected"], ["waived"], "code_strict", False, True),
    ([], ["waived"], "code_strict", True, False),
])
def test_context_estimates_owned_scope(app, paths, labels, profile, available, warning):
    app.tasks.add_task("demo", TaskSpec("T", "Task", owned_paths=tuple(paths), labels=tuple(labels)))
    app.tasks.update_task_context("demo", "T", {"completion_summary": {"changed_files": ["old.py"]}})
    estimate = app.dispatch("GET", f"{TASKS}/T/context", query={"view": "author"}).body["context"]["expected_review_profile"]
    assert estimate["profile"] == profile
    assert estimate["basis"] == ("owned_paths_and_labels" if paths else "no_paths_declared")
    assert "dcp land" in estimate["note"] and "Git" in estimate["note"]
    assert estimate.get("available_exempt_labels") == (EXEMPT_LABELS if available else None)
    assert estimate.get("exempt_guidance") == (POLICY["exempt_guidance"] if available else None)
    assert ("warning" in estimate) == warning
    if warning:
        assert paths[-1] in estimate["warning"] and "code_strict" in estimate["warning"]
    if profile == "reports":
        for key in ("summary", "focus_checks", "explicitly_out_of_scope", "allow_reject_on_major"):
            assert estimate[key] == CHECKLIST[key]


@pytest.mark.parametrize("state", ["awaiting_acceptance", "done"])
@pytest.mark.parametrize("changed", [[], ["src/app.py"]])
def test_context_prefers_delivered_paths_when_available(app, state, changed):
    app.tasks.add_task("demo", TaskSpec("T", "Task", owned_paths=("notes/a.md",), labels=("waived",)))
    settle = app.tasks.complete_task if state == "done" else app.tasks.mark_awaiting_acceptance
    settle("demo", "T", summary={"changed_files": changed})
    estimate = app.dispatch("GET", f"{TASKS}/T/context").body["context"]["expected_review_profile"]
    assert estimate["basis"] == ("delivered_changed_files" if changed else "owned_paths_and_labels")
    assert estimate["profile"] == ("code_strict" if changed else "exempt")


def test_warnings_for_effective_paths_and_labels(app):
    add = dispatch(app, "POST", TASKS, {"task_id": "T", "title": "Task", "labels": ["WAIVED"],
                                        "owned_paths": ["inputs", "docs/file.py", "protected", "tools/**"]})
    assert add.status == 201
    warning, = add.body["warnings"]
    assert "warnings" not in add.body["task"]
    for phrase in ("inputs", "docs/file.py", "protected", "ignored at land time", "code_strict"):
        assert phrase in warning
    assert "tools/**" not in warning
    for body, offender in [
        ({"owned_paths": ["tools/**"]}, "tools/**"), ({"title": "Renamed"}, None),
        ({"owned_paths": ["notes/a.md"]}, None), ({"remove_labels": ["WAIVED"]}, None),
        ({"owned_paths": ["inputs"]}, None), ({"add_labels": ["review:exempt"]}, "inputs"),
        ({"labels": []}, None),
    ]:
        resp = dispatch(app, "PATCH", f"{TASKS}/T", body)
        assert resp.status == 200
        if offender:
            assert offender in resp.body["warnings"][0]
        else:
            assert resp.body["warnings"] == []


def test_warning_checks_directory_and_glob_without_matching_empty_prefix():
    for path in (" /inputs/ ", "inputs/**", "protected", "tools", "bin/*.run", "Dockerfile/**", "**/*.py"):
        assert check_exempt_label_paths_warning(POLICY, [path], ["Review:Exempt"])
    for path in ("", "  / ", "*", "**", "notes/**", "inputs-old", "protected-notes", "tools.txt"):
        assert check_exempt_label_paths_warning(POLICY, [path], ["waived"]) is None


def test_local_cli_shows_warnings_and_context(app, capsys):
    def task(action, *args):
        assert main(["--db", str(app.db.path), "task", action, "--project", "demo", *args]) == 0
        return json.loads(capsys.readouterr().out)

    added = task("add", "--id", "T", "--title", "Publish", "--label", "waived", "--paths", "inputs")
    assert "inputs" in added["warnings"][0]
    assert "src/file.py" in task("update", "--id", "T", "--paths", "src/file.py")["warnings"][0]
    estimate = task("context", "--id", "T")["context"]["expected_review_profile"]
    assert estimate["profile"] == "code_strict" and "src/file.py" in estimate["warning"]


@pytest.fixture
def authorized_app(app, monkeypatch):
    principals = []
    for actor, scopes in (("writer", ["tasks:write"]), ("operator", ["tasks:write", "projects:write"])):
        env = f"TEST_{actor.upper()}_TOKEN"
        monkeypatch.setenv(env, f"secret-token-for-{actor}")
        principals.append({"token_env": env, "name": actor, "projects": ["demo"], "scopes": scopes})
    app.auth = Authenticator.from_dict({"principals": principals})
    return app


@pytest.mark.parametrize("prefix", ["/v1", "/ui/api"])
@pytest.mark.parametrize("history", [
    {"review_reject_count": 1}, {"review_feedback": {"verdict": "reject"}},
    {"locked_rework_findings": [{"finding_id": "F"}]},
])
def test_new_exemption_requires_operator_only_after_rejection(authorized_app, prefix, history):
    app = authorized_app
    tasks = f"{prefix}/projects/demo/tasks"
    path = f"{tasks}/T"
    assert dispatch(app, "POST", tasks, {"task_id": "T", "title": "Task", "labels": ["review:exempt"]},
                    "writer").status == 201
    app.tasks.update_task_context("demo", "T", {"review_reject_count": 0})
    assert dispatch(app, "PATCH", path, {"remove_labels": ["review:exempt"]}, "writer").status == 200
    assert dispatch(app, "PATCH", path, {"add_labels": ["review:exempt"]}, "writer").status == 200
    app.tasks.update_task_context("demo", "T", history)
    for update in ({"title": "Report"}, {"acceptance": ["Reconcile counts"]},
                   {"add_labels": ["tag"]}, {"labels": ["Review:Exempt", "tag"]}):
        assert dispatch(app, "PATCH", path, update, "writer").status == 200
    assert dispatch(app, "PATCH", path, {"add_labels": ["waived"]}, "writer").status == 403
    assert dispatch(app, "PATCH", path, {"labels": ["tag"]}, "writer").status == 200
    for key in ("add_labels", "labels"):
        attempt = dispatch(app, "PATCH", path, {key: ["REVIEW:EXEMPT"], "title": "Denied"}, "writer")
        assert attempt.status == 403 and "projects:write" in attempt.body["message"]
        record = app.tasks.get("demo", "T")
        assert record.context["labels"] == ["tag"] and record.title == "Report"
    accepted = dispatch(app, "PATCH", path, {"add_labels": ["review:exempt"]}, "operator")
    assert accepted.status == 200
    assert "review:exempt" in app.tasks.get("demo", "T").context["labels"]
    if prefix == "/ui/api":
        assert "review:exempt" in accepted.body["task"]["labels"] and "context" not in accepted.body["task"]
    else:
        assert "review:exempt" in accepted.body["task"]["context"]["labels"]


def test_guard_rechecks_history_at_write_time_on_blocked_task(authorized_app, monkeypatch):
    app = authorized_app
    app.tasks.add_task("demo", TaskSpec("T", "Blocked"), blocked_reason="Waiting")
    get = app.tasks.get

    def reject_after_read(pid, tid, **kwargs):
        rec = get(pid, tid, **kwargs)
        if "conn" not in kwargs and not rec.context.get("review_reject_count"):
            app.tasks.update_task_context(pid, tid, {"review_reject_count": 1})
        return rec

    monkeypatch.setattr(app.tasks, "get", reject_after_read)
    attempt = dispatch(app, "PATCH", f"{TASKS}/T", {"add_labels": ["waived"]}, "writer")
    assert attempt.status == 403
    assert not get("demo", "T").context.get("labels")
