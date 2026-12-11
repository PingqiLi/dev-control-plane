"""Public settings, field-level editing and board information architecture."""
import json
import subprocess
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.core.auth import Authenticator
from dcp.server import ControlPlaneApp
from dcp.server.proxy_access import TrustedProxyConfig
from dcp.server.ui import ASSETS, UI_JS, build_live_board_state, render_board_page, render_task_details_html
from test_ui_trust import Page

BASE = "/v1/projects/demo"
SETTINGS = BASE + "/settings"
PROJECT = "/ui/projects/demo"
SCOPES = {"tasks": (["demo"], ["tasks:read"]), "project": (["demo"], ["projects:read"]),
          "writer": (["demo"], ["projects:read", "projects:write", "operations:write"]),
          "operator": (["demo"], ["tasks:read", "tasks:write", "projects:read", "projects:write"]),
          "other": (["other"], ["tasks:read", "projects:write"]), "system": (["*"], ["projects:read"])}
SECRET = "private-value-never-public"


def call(app, method, path, actor="tasks", data=None, query=None):
    return app.dispatch(method, path, headers={"Authorization": f"Bearer test-actor-{actor}-credential",
                        "Content-Type": "application/json"}, raw_body=json.dumps(data or {}).encode(), query=query)


@pytest.fixture
def app(tmp_path, monkeypatch):
    auth = Authenticator.from_dict({"principals": [
        {"name": name, "token_env": name.upper(), "projects": projects, "scopes": scopes}
        for name, (projects, scopes) in SCOPES.items()
    ]}, environ={name.upper(): f"test-actor-{name}-credential" for name in SCOPES})
    app = ControlPlaneApp(StateDB(tmp_path / "db"), auth=auth)
    monkeypatch.setenv("TEST_BACKUP_CREDENTIAL", SECRET)
    app.projects.register(ProjectSpec.from_dict({"id": "demo", "private": {"token": SECRET},
        "verify": {"commands": [{"name": "unit", "cmd": ["echo", SECRET], "paths": ["src/**"]}]},
        "protected_paths": ["src/core"], "review": {"post_land": {"enabled": False},
            "signoff": {"human_signoff_labels": ["sign"]}},
        "git_backup": {"token_env": "TEST_BACKUP_CREDENTIAL"}, "operator_notify": {"enabled": True}}))
    yield app
    app.db.close()


def test_claimed_task_detail_is_display_only_and_editable(app):
    app.tasks.add_task("demo", TaskSpec("T-1", "One", owned_paths=("docs/a,b.md",),
                       context={"labels": ["one"], "private": SECRET, "owner_gen": 123}))
    claim = app.tasks.claim_task("demo", "T-1", owner_thread="worker", harness="codex")
    resp = call(app, "GET", "/ui/api/projects/demo/tasks/T-1/detail")
    assert resp.status == 200
    assert "claim_token" not in resp.body["task"]
    assert "claim_token" not in json.dumps(resp.body)
    assert claim.claim_token and claim.claim_token not in json.dumps(resp.body)
    assert SECRET not in json.dumps(resp.body)
    task = resp.body["task"]
    assert not {"owner_gen", "context", "owner_thread"} & task.keys()
    assert task["labels"] == ["one"] and task["owned_paths"] == ["docs/a,b.md"]
    assert task["updated_at"] == claim.updated_at
    assert task["expected_description_cas_sha256"] == resp.body["description_cas_sha256"]
    assert "允许修改路径" in resp.body["html"] and "当前路径锁" in resp.body["html"]


def test_sections_policy_preview_and_runtime_are_scoped(app):
    for actor in ("tasks", "project"):
        resp = call(app, "GET", SETTINGS, actor)
        assert resp.status == 200
        sections = resp.body["sections"]
        assert set(sections) == {"overview", "tasks", "verify", "review", "execution", "integrations", "patrol"}
        for section in sections.values():
            assert all(set(field) == {"value", "source", "observed_at"} and field["source"] for field in section.values())
        assert sections["integrations"]["git_backup"]["value"]["credential_configured"] is True
        assert SECRET not in json.dumps(resp.body) and "TEST_BACKUP_CREDENTIAL" not in json.dumps(resp.body)
        for name in sections:
            page = call(app, "GET", PROJECT, actor, query={"view": "settings", "section": name})
            assert page.status == 200 and "项目设置" in page.raw_bytes.decode()
            assert SECRET.encode() not in page.raw_bytes and b'data-operation="pause"' not in page.raw_bytes
    plan = call(app, "POST", SETTINGS + "/explain", data={"changed_files": ["src/core/job.py"], "labels": ["sign"]})
    assert plan.status == 200, plan.body
    assert [c["name"] for c in plan.body["verify"]["commands"]] == ["unit"]
    assert plan.body["signoff"]["required"] and plan.body["protected_paths"] == {"src/core": ["src/core/job.py"]}
    assert SECRET not in json.dumps(plan.body) and "cmd" not in plan.body["verify"]["commands"][0]
    assert plan.body["review"]["post_land"]["enabled"] is False
    assert call(app, "GET", SETTINGS, "other").status == 403
    assert call(app, "GET", "/v1/system/overview", "project").status == 403
    overview = call(app, "GET", "/v1/system/overview", "system")
    assert overview.status == 200 and SECRET not in json.dumps(overview.body)
    assert overview.body["storage"]["sqlite_bytes"] > 0 and overview.body["storage"]["core_snapshot"] is None
    assert overview.body["security"]["auth_enabled"] and overview.body["service"]["uptime_seconds"] >= 0
    assert "未知" in call(app, "GET", "/ui/system", "system").raw_bytes.decode()


def test_draft_preview_apply_and_stale_write(app):
    draft = {"changes": {"patrol.enabled": True, "task_display_prefixes": [{"label": "Ops", "prefix": "OPS"}]}}
    preview = call(app, "POST", SETTINGS + "/patch-preview", data=draft)
    assert preview.status == 200, preview.body
    assert tomllib.loads(preview.body["toml"]) == {"patrol": {"enabled": True}, "task_display_prefixes": draft["changes"]["task_display_prefixes"]}
    assert preview.body["diff"].startswith("--- a/project.toml")
    assert "patrol" not in app.projects.get("demo").spec.config
    assert call(app, "PATCH", BASE, "writer", draft).status == 400
    apply = {**draft, "expected_updated_at": preview.body["expected_updated_at"]}
    assert call(app, "PATCH", BASE, data=apply).status == 403
    assert call(app, "PATCH", BASE, "writer", apply).status == 200
    assert app.projects.get("demo").spec.config["verify"]["commands"][0]["cmd"][1] == SECRET
    assert call(app, "PATCH", BASE, "writer", apply).status == 409
    for key in ("verify.commands", "verify.repo_path", "protected_paths", "auth", "compound.solutions_dir", "review.signoff"):
        invalid = {"changes": {key: True}}
        assert call(app, "POST", SETTINGS + "/patch-preview", data=invalid).status == 400
        assert call(app, "PATCH", BASE, "writer", {**invalid, "expected_updated_at": app.projects.get("demo").updated_at}).status == 400
    assert call(app, "POST", SETTINGS + "/patch-preview", data={"changes": {"patrol.enabled": "yes"}}).status == 400


def test_repo_manifest_requires_reviewed_update(app, tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
    # Build the fixture tree/ref with plumbing; the task worktree remains untouched.
    def git(*args, input=None):
        return subprocess.run(["git", "-C", repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                              *args], input=input, capture_output=True, text=True, check=True).stdout.strip()
    blob = git("hash-object", "-w", "--stdin", input='[project]\nid="demo"\n')
    tree = git("mktree", input=f"100644 blob {blob}\tproject.toml\n")
    git("update-ref", "refs/heads/main", git("commit-tree", tree, "-m", "fixture"))
    spec = app.projects.get("demo").spec
    record = app.projects.update_config(replace(spec, config={**spec.config, "verify": {**spec.config["verify"], "repo_path": str(repo)}}))
    assert call(app, "GET", SETTINGS).body["can_apply_directly"] is False
    draft = {"changes": {"compound.enabled": True}}
    assert call(app, "POST", SETTINGS + "/patch-preview", data=draft).status == 200
    assert call(app, "PATCH", BASE, "writer", {**draft, "expected_updated_at": record.updated_at}).status == 409


def test_operations_and_proxy_origin(app):
    assert call(app, "POST", BASE + "/pause", data={"settings_action": True}).status == 403
    app.proxy_access = TrustedProxyConfig.from_dict({"enabled": True, "origin": "https://proxy.test", "allowed_users": ["tester"]})
    headers = {"Host": "proxy.test", "Origin": "https://proxy.test", "X-Forwarded-User": "tester", "Content-Type": "application/json"}
    def post(path, body):
        return app.dispatch("POST", path, headers=headers, client_host="127.0.0.1", raw_body=json.dumps(body).encode())
    assert post(BASE + "/pause", {"settings_action": True}).body == {"state": "paused"}
    assert post(BASE + "/resume", {"settings_action": True}).body == {"state": "active"}
    notify = {"project_id": "demo", "settings_action": True}
    assert post("/v1/operator-notifications/test", {**notify, "dry_run": True}).body["dry_run"]
    assert post("/v1/operator-notifications/test", notify).body["queued"]
    assert post(BASE + "/patrol/run", {}).status == 409
    spec = app.projects.get("demo").spec
    app.projects.update_config(replace(spec, config={**spec.config, "patrol": {"enabled": True}}))
    assert post(BASE + "/patrol/run", {}).status == 200
    headers["Origin"] = "https://other.test"
    assert post(BASE + "/pause", {"settings_action": True}).status == 403


def test_board_navigation_actions_and_badge_units():
    proj = {"project_id": "demo", "default_branch": "trunk", "config": {"verify": {"commands": [{"name": "unit"}]}}}
    task = {"task_id": "A", "title": "Example", "state": "ready", "context": {"goal_alignment": {"track": "goal"}}}
    params = dict(active_project=proj, tasks=[task], progress={"active_leases": [{"path_prefix": "src", "task_id": "B", "owner_thread": "worker"}]},
                  ready_next_ids=set(), operations=[])
    board = Page(render_board_page(projects=[proj], health={}, **params))
    nav = board.root.find(".//nav[@class='sb-nav']")
    assert nav.find("./button[@data-nav-view='infra']/span[last()]").text == "0"
    assert nav.find("./button[@data-nav-view='compound']") is None and nav.find("./button[@data-nav-view='review']") is None
    assert "trunk" in "".join(board.by_id("project-empty").itertext())
    for name in ("new-task", "edit-task", "cancel-task", "worker-prompt", "complete-task", "requeue-task"):
        assert board.by_id(board.by_id("dlg-" + name).get("aria-labelledby")) is not None
    for name in ("form-new-task", "form-edit-task"):
        assert board.by_id(name).find(".//details//textarea[@name='owned_paths']") is not None
    assert build_live_board_state(**params)["counts"]["goal_open_cnt"] == 1
    task["state"] = "cancelled"
    assert build_live_board_state(**params)["counts"]["goal_open_cnt"] == 0
    task["state"] = "ready"
    detail = render_task_details_html({**task, "acceptance": ["End condition"]}, active_pid="demo", task_state_map={})
    assert detail.index("认领任务") < detail.index("End condition")
    assert "高级操作" in detail and "取消任务" in detail
    assert "settings.js" in ASSETS and ASSETS["settings.js"].data.decode() in UI_JS


def test_browser_paths_drafts_and_goal_badge():
    script = Path(__file__).with_name("ui_trust_actions.cjs")
    subprocess.run(["node", str(script), "--settings-regressions"], input=UI_JS, text=True, check=True)


def test_mobile_sheet_refresh_and_force_rework_confirmation():
    script = Path(__file__).with_name("ui_settings_actions.cjs")
    subprocess.run(["node", str(script)], input=UI_JS, text=True, check=True)

def test_manual_acceptance_same_count_in_both_project_switchers():
    project = {"project_id": "demo"}
    tasks = [{"task_id": "manual", "title": "Check equipment", "state": "awaiting_acceptance"}]
    status = {"trigger": {"manual_task_ids": ["manual"], "task_ids": []}}
    params = dict(active_project=project, tasks=tasks, progress={"total": 1}, ready_next_ids=set(),
                  operations=[], acceptance_status=status)
    page = Page(render_board_page(projects=[project, {"project_id": "other"}], health={}, **params))
    assert page.by_id("sidebar-inbox-count").text == "1"
    badges = page.root.findall(".//*[@data-project-count='1']")
    assert len(badges) == 2 and all(b.text == "1 待办" for b in badges)
    assert build_live_board_state(**params)["counts"]["inbox"] == 1


def test_protected_manifest_edit_from_browser_fails_before_full_replace(app):
    spec = app.projects.get("demo").spec.to_dict()
    spec["config"]["verify"]["commands"] = [{"name": "changed", "cmd": ["true"]}]
    denied = app.dispatch("PATCH", BASE, headers={"Host": "example.test", "Origin": "https://example.test",
        "Authorization": "Bearer test-actor-writer-credential", "Content-Type": "application/json"},
        raw_body=json.dumps(spec).encode())
    assert denied.status == 400
    assert app.projects.get("demo").spec.config["verify"]["commands"][0]["name"] == "unit"
    assert call(app, "POST", SETTINGS + "/patch-preview", "project", {"changes": {"compound.enabled": True}}).status == 403


def test_browser_mutation_endpoints_never_leak_claim_token_or_internal_context(app):
    from dcp.core.tasks import TaskSpec

    app.tasks.add_task(
        "demo",
        TaskSpec(
            task_id="SEC-1",
            title="Sensitive claimed task",
            owned_paths=("src/a.py",),
            context={"private": "TOPSECRET_VALUE", "labels": ["domain:core"]},
        ),
    )
    claimed = app.tasks.claim_task("demo", "SEC-1", owner_thread="worker-1", harness="codex")
    token = claimed.claim_token
    assert token

    patch_resp = call(app, "PATCH", "/ui/api/projects/demo/tasks/SEC-1", "operator", {"title": "Updated title"})
    assert patch_resp.status == 200
    patch_raw = json.dumps(patch_resp.body)
    assert "claim_token" not in patch_resp.body["task"]
    assert token not in patch_raw
    assert "TOPSECRET_VALUE" not in patch_raw

    spec = app.projects.get("demo").spec.to_dict()
    spec["config"]["review"]["pre_land"] = {"enabled": True, "mode": "gated"}
    app.projects.update_config(ProjectSpec.from_dict(spec))

    waive_resp = call(
        app,
        "POST",
        "/ui/api/projects/demo/tasks/SEC-1/decision",
        "operator",
        {"action": "waive_pre_land", "note": "docs-only", "expected_commit_sha": "a" * 40},
    )
    assert waive_resp.status == 200
    waive_raw = json.dumps(waive_resp.body)
    assert "claim_token" not in waive_resp.body["task"]
    assert token not in waive_raw
    assert "TOPSECRET_VALUE" not in waive_raw

    head_sys = call(app, "HEAD", "/ui/system", "system")
    assert head_sys.status == 200

    app.schedules.upsert(project_id="demo", schedule_id="nightly", kind="patrol", interval_seconds=3600)
    exec_page = call(app, "GET", "/ui/projects/demo", "tasks", query={"view": "settings", "section": "execution"})
    assert exec_page.status == 200
    assert "看板阻塞巡检" in exec_page.raw_bytes.decode("utf-8")

