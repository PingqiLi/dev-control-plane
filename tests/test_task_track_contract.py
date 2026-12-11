"""Tests for CLI-38: explicit task track contract, CLI --track & clear help, guide output, and UI modal."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from dcp.cli.main import build_parser, main as cli_main
from dcp.core.db import StateDB
from dcp.core.projects import ProjectSpec
from dcp.core.tasks import TaskSpec
from dcp.server.app import ControlPlaneApp


def _inline_catalog(*bound_task_ids: str) -> dict[str, Any]:
    return {
        "version": "v1",
        "gate_label": "准入进度",
        "groups": [
            {
                "id": "G1",
                "code": "OPS",
                "name": "运行稳定",
                "nodes": [
                    {
                        "id": "OPS-01",
                        "code": "OPS-01",
                        "kind": "result",
                        "weight": 10,
                        "earned": 0,
                        "tasks": list(bound_task_ids),
                        "outcome": "核心稳定验收项",
                    }
                ],
            }
        ],
    }


def _make_app(
    tmp_path: Path,
    *,
    goal_catalog_cfg: dict[str, Any] | None = None,
    prefix_rules: list[dict[str, str]] | None = None,
) -> ControlPlaneApp:
    db = StateDB(tmp_path / "track_contract.sqlite3")
    app = ControlPlaneApp(db)
    cfg: dict[str, Any] = {}
    if prefix_rules is not None:
        cfg["task_display_prefixes"] = prefix_rules
    if goal_catalog_cfg is not None:
        cfg["goal_catalog"] = goal_catalog_cfg
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config=cfg,
        )
    )
    return app


def test_cli_help_is_explicit_and_unambiguous() -> None:
    parser = build_parser()
    task_sub = next(a for a in parser._actions if isinstance(a, type(parser._subparsers._group_actions[0]))).choices["task"]
    sub_actions = next(a for a in task_sub._actions if hasattr(a, "choices") and isinstance(a.choices, dict))
    add_help = sub_actions.choices["add"].format_help()
    upd_help = sub_actions.choices["update"].format_help()

    for expected in (
        "--track {bug,roadmap,chore,post-gate,gate}",
        "P0=10, P1=30, P2=60",
        "Category label (--label <category>)",
        "Task track (--track <choice>)",
        "scope:gate",
        "dcp guide",
    ):
        assert expected in add_help
    for forbidden in ("scope:pre-live", "pre-live", "Go-Live", "post-go-live"):
        assert forbidden not in add_help

    for expected in (
        "--track {bug,roadmap,chore,post-gate,gate}",
        "REPLACE ALL task labels",
        "--add-label / --remove-label : incremental",
        "--clear-labels",
    ):
        assert expected in upd_help


def test_cli_task_add_and_update_track_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_path = tmp_path / "cli_track.sqlite3"
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={
                "task_display_prefixes": [
                    {"label": "domain:ops", "prefix": "OPS", "description": "Operations tasks"},
                ],
                "goal_catalog": {
                    "inline": _inline_catalog(),
                    "require_track_label": True,
                    "require_category_label": True,
                },
            },
        )
    )

    # 1. Missing --track rejected cleanly in strict mode
    rc_fail = cli_main(
        [
            "--db", str(db_path),
            "task", "add", "--project", "demo",
            "--title", "Missing track",
            "--label", "domain:ops",
        ]
    )
    assert rc_fail != 0
    captured = capsys.readouterr()
    combined_err = captured.out + captured.err
    assert "--track" in combined_err
    assert "bug|roadmap|chore|post-gate|gate" in combined_err

    # 2. Valid --track bug succeeds with OPS-1 and both labels
    rc_bug = cli_main(
        [
            "--db", str(db_path),
            "task", "add", "--project", "demo",
            "--title", "Fix lock leak",
            "--label", "domain:ops",
            "--track", "bug",
            "--priority", "10",
        ]
    )
    assert rc_bug == 0
    created_bug = json.loads(capsys.readouterr().out)["task"]
    assert created_bug["task_id"] == "OPS-1"
    assert set(created_bug["context"]["labels"]) == {"domain:ops", "bug"}

    # 3. Incremental --track roadmap on update switches bug -> roadmap while preserving domain:ops
    rc_upd = cli_main(
        [
            "--db", str(db_path),
            "task", "update", "--project", "demo",
            "--id", "OPS-1",
            "--track", "roadmap",
        ]
    )
    assert rc_upd == 0
    updated_1 = json.loads(capsys.readouterr().out)["task"]
    assert set(updated_1["context"]["labels"]) == {"domain:ops", "roadmap"}

    # 4. --track gate combined with --add-label bug keeps BOTH scope:gate and bug while dropping roadmap
    rc_upd2 = cli_main(
        [
            "--db", str(db_path),
            "task", "update", "--project", "demo",
            "--id", "OPS-1",
            "--track", "gate",
            "--add-label", "bug",
        ]
    )
    assert rc_upd2 == 0
    updated_2 = json.loads(capsys.readouterr().out)["task"]
    assert set(updated_2["context"]["labels"]) == {"domain:ops", "scope:gate", "bug"}

    # 5. Combining --track with --clear-labels fails cleanly
    rc_conflict = cli_main(
        [
            "--db", str(db_path),
            "task", "update", "--project", "demo",
            "--id", "OPS-1",
            "--track", "bug",
            "--clear-labels",
        ]
    )
    assert rc_conflict != 0
    conflict_cap = capsys.readouterr()
    assert "cannot combine --track with --clear-labels" in (conflict_cap.out + conflict_cap.err)


def test_goal_catalog_require_track_label_and_category_enforcement(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path,
        prefix_rules=[{"label": "domain:ops", "prefix": "OPS", "description": "Operations"}],
        goal_catalog_cfg={
            "inline": _inline_catalog("BOUND-90"),
            "require_track_label": True,
            "require_category_label": True,
        },
    )

    # 1. Missing track -> HTTP 400 with actionable example
    r_no_track = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks",
        raw_body=json.dumps({"title": "No track", "labels": ["domain:ops"]}).encode("utf-8"),
    )
    assert r_no_track.status == 400
    assert "--track <bug|roadmap|chore|post-gate|gate>" in str(r_no_track.body)
    assert "--label domain:ops --track bug" in str(r_no_track.body)

    # 2. Missing category label -> HTTP 400 listing valid categories
    r_no_cat = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks",
        raw_body=json.dumps({"title": "No category", "track": "bug"}).encode("utf-8"),
    )
    assert r_no_cat.status == 400
    assert "domain:ops" in str(r_no_cat.body)

    # 3. Valid track="bug" via HTTP API -> HTTP 201, zero warnings
    r_bug = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks",
        raw_body=json.dumps({"title": "Fix bug", "labels": ["domain:ops"], "track": "bug"}).encode("utf-8"),
    )
    assert r_bug.status == 201, r_bug.body
    assert r_bug.body["task"]["task_id"] == "OPS-1"
    assert set(r_bug.body["task"]["context"]["labels"]) == {"domain:ops", "bug"}
    assert r_bug.body["warnings"] == []

    # 4. Valid track="gate" -> HTTP 201 with non-fatal binding reminder warning
    r_gate = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks",
        raw_body=json.dumps({"title": "Gate blocker", "labels": ["domain:ops"], "track": "gate"}).encode("utf-8"),
    )
    assert r_gate.status == 201, r_gate.body
    assert set(r_gate.body["task"]["context"]["labels"]) == {"domain:ops", "scope:gate"}
    assert any("not yet bound to any goal_catalog node" in w for w in r_gate.body["warnings"])

    # 5. Explicitly pre-bound catalog task ID passes without requiring a track label
    r_bound = app.dispatch(
        "POST",
        "/v1/projects/demo/tasks",
        raw_body=json.dumps({"task_id": "BOUND-90", "title": "Pre-bound gate task", "labels": ["domain:ops"]}).encode("utf-8"),
    )
    assert r_bound.status == 201, r_bound.body
    assert r_bound.body["warnings"] == []

    # 6. Stripping track via PATCH on unbound active task is rejected BEFORE mutating DB
    r_strip = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/OPS-1",
        raw_body=json.dumps({"remove_labels": ["bug"]}).encode("utf-8"),
    )
    assert r_strip.status == 400
    assert set(app.tasks.get("demo", "OPS-1").context["labels"]) == {"domain:ops", "bug"}

    # 7. PATCH {"track": "chore"} transitions bug -> chore cleanly
    r_switch = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/OPS-1",
        raw_body=json.dumps({"track": "chore"}).encode("utf-8"),
    )
    assert r_switch.status == 200, r_switch.body
    assert set(r_switch.body["task"]["context"]["labels"]) == {"domain:ops", "chore"}

    # 8. Legacy trackless task in DB can still have its title/priority edited without touching labels
    app.tasks.add_task("demo", TaskSpec("OPS-99", "Legacy untagged", labels=("domain:ops",)))
    r_legacy_title = app.dispatch(
        "PATCH",
        "/v1/projects/demo/tasks/OPS-99",
        raw_body=json.dumps({"priority": 15}).encode("utf-8"),
    )
    assert r_legacy_title.status == 200, r_legacy_title.body


def test_goal_catalog_soft_warning_mode_and_non_catalog_quiet(tmp_path: Path) -> None:
    app_soft = _make_app(
        tmp_path / "soft",
        prefix_rules=[{"label": "domain:ops", "prefix": "OPS"}],
        goal_catalog_cfg={"inline": _inline_catalog()},
    )
    r_soft = app_soft.dispatch(
        "POST",
        "/v1/projects/demo/tasks",
        raw_body=json.dumps({"title": "Untracked soft", "labels": ["domain:ops"]}).encode("utf-8"),
    )
    assert r_soft.status == 201
    assert any("--track <bug|roadmap|chore|post-gate|gate>" in w for w in r_soft.body["warnings"])

    app_plain = _make_app(tmp_path / "plain", prefix_rules=[{"label": "domain:ops", "prefix": "OPS"}])
    r_plain = app_plain.dispatch(
        "POST",
        "/v1/projects/demo/tasks",
        raw_body=json.dumps({"title": "Plain project task", "labels": ["domain:ops"]}).encode("utf-8"),
    )
    assert r_plain.status == 201
    assert r_plain.body["warnings"] == []


def test_guide_emits_goal_catalog_track_contract_and_unambiguous_commands(tmp_path: Path) -> None:
    app_gc = _make_app(
        tmp_path / "gc",
        prefix_rules=[{"label": "layer:L7-runtime-kernel", "prefix": "OPS"}],
        goal_catalog_cfg={
            "inline": _inline_catalog(),
            "require_track_label": True,
            "require_category_label": True,
            "gate_scope_labels": ["scope:m1-hard"],
            "non_gate_labels": ["track:sandbox"],
        },
    )
    resp = app_gc.dispatch("GET", "/v1/projects/demo/guide")
    assert resp.status == 200
    body = resp.body
    pol = body["goal_catalog_policy"]
    assert pol["enabled"] is True
    assert pol["require_track_label"] is True
    assert pol["require_category_label"] is True
    assert pol["gate_scope_labels"] == ["scope:m1-hard"]
    assert pol["non_gate_labels"] == ["track:sandbox"]
    assert len(pol["tracks"]) == 5

    md = body["markdown"]
    assert "## Task Tracks (Goal Catalog)" in md
    assert "**REQUIRED**" in md
    assert "`--track bug`" in md
    assert "`--track gate`" in md
    assert "`scope:m1-hard`" in md
    assert "`track:sandbox`" in md
    assert "--label layer:L7-runtime-kernel --track bug" in body["commands"]["add"]
    assert "--label layer:L7-runtime-kernel --track gate" in body["commands"]["add_gate"]
    assert "--track <bug|roadmap|chore|post-gate|gate>" in body["commands"]["update"]

    # Non-catalog project keeps guide uncluttered
    app_plain = _make_app(tmp_path / "plain", prefix_rules=[{"label": "domain:core", "prefix": "CORE"}])
    resp_plain = app_plain.dispatch("GET", "/v1/projects/demo/guide")
    assert resp_plain.status == 200
    assert resp_plain.body["goal_catalog_policy"]["enabled"] is False
    assert "## Task Tracks (Goal Catalog)" not in resp_plain.body["markdown"]
    assert "add_gate" not in resp_plain.body["commands"]


def test_ui_new_task_modal_renders_track_selector_and_valid_js(tmp_path: Path) -> None:
    app_gc = _make_app(
        tmp_path / "gc_ui",
        prefix_rules=[{"label": "domain:ops", "prefix": "OPS"}],
        goal_catalog_cfg={"inline": _inline_catalog(), "require_track_label": True},
    )
    html_gc = app_gc.dispatch("GET", "/ui/projects/demo").raw_bytes.decode("utf-8")
    assert 'id="new-task-track"' in html_gc
    assert 'name="track" id="new-task-track" class="select-input" required' in html_gc
    assert 'value="bug"' in html_gc
    assert 'value="gate"' in html_gc
    assert 'style="' not in html_gc
    assert "onclick=" not in html_gc

    app_plain = _make_app(tmp_path / "plain_ui")
    html_plain = app_plain.dispatch("GET", "/ui/projects/demo").raw_bytes.decode("utf-8")
    assert 'id="new-task-track"' not in html_plain

    node_bin = shutil.which("node")
    if node_bin is not None:
        js_path = Path(__file__).resolve().parents[1] / "src" / "dcp" / "server" / "ui" / "assets" / "app.js"
        proc = subprocess.run([node_bin, "--check", str(js_path)], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"node --check failed: {proc.stderr}"


def test_custom_project_gate_scope_label_dynamically_maps_track_gate(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Projects configuring gate_scope_labels=['scope:pre-live'] dynamically map --track gate -> scope:pre-live."""
    db_path = tmp_path / "custom_gate_track.sqlite3"
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(
        ProjectSpec(
            project_id="quant",
            provider="local",
            host="localhost",
            repository_id="quant",
            repository_slug="org/quant",
            default_branch="main",
            adapter="generic.v1",
            config={
                "task_display_prefixes": [{"label": "domain:ops", "prefix": "OPS"}],
                "goal_catalog": {
                    "inline": _inline_catalog(),
                    "require_track_label": True,
                    "gate_scope_labels": ["scope:pre-live"],
                },
            },
        )
    )

    # 1. Guide & UI reflect the project's custom gate_track_label without domain hardcoding
    guide_resp = app.dispatch("GET", "/v1/projects/quant/guide")
    assert guide_resp.status == 200
    pol = guide_resp.body["goal_catalog_policy"]
    assert pol["gate_track_label"] == "scope:pre-live"
    assert pol["track_labels"]["gate"] == "scope:pre-live"
    gate_spec = next(sp for sp in pol["tracks"] if sp["track"] == "gate")
    assert gate_spec["label"] == "scope:pre-live"
    assert "scope:pre-live" in gate_spec["ui_label"]
    assert "Go-Live" not in guide_resp.body["markdown"]
    assert "`scope:pre-live`" in guide_resp.body["markdown"]

    ui_html = app.dispatch("GET", "/ui/projects/quant").raw_bytes.decode("utf-8")
    assert "准入门禁项 (scope:pre-live · 需绑定验收项)" in ui_html

    # 2. Missing track error dynamically cites the project's gate_track_label
    r_missing = app.dispatch(
        "POST",
        "/v1/projects/quant/tasks",
        raw_body=json.dumps({"title": "Missing track", "labels": ["domain:ops"]}).encode("utf-8"),
    )
    assert r_missing.status == 400
    assert "gate=scope:pre-live gate blocker" in str(r_missing.body)

    # 3. CLI `task add --track gate` resolves dynamically on the server to `scope:pre-live`
    rc_add = cli_main(
        [
            "--db", str(db_path),
            "task", "add", "--project", "quant",
            "--title", "Custom gate blocker",
            "--label", "domain:ops",
            "--track", "gate",
        ]
    )
    assert rc_add == 0
    created = json.loads(capsys.readouterr().out)["task"]
    assert set(created["context"]["labels"]) == {"domain:ops", "scope:pre-live"}

    # 4. CLI `task update --track bug` cleanly drops `scope:pre-live` and switches to `bug`
    rc_to_bug = cli_main(
        [
            "--db", str(db_path),
            "task", "update", "--project", "quant",
            "--id", created["task_id"],
            "--track", "bug",
        ]
    )
    assert rc_to_bug == 0
    switched_bug = json.loads(capsys.readouterr().out)["task"]
    assert set(switched_bug["context"]["labels"]) == {"domain:ops", "bug"}

    # 5. CLI `task update --track gate` switches back to `scope:pre-live`
    rc_to_gate = cli_main(
        [
            "--db", str(db_path),
            "task", "update", "--project", "quant",
            "--id", created["task_id"],
            "--track", "gate",
        ]
    )
    assert rc_to_gate == 0
    switched_gate = json.loads(capsys.readouterr().out)["task"]
    assert set(switched_gate["context"]["labels"]) == {"domain:ops", "scope:pre-live"}

    # 6. Explicit `gate_track_label` takes precedence over `gate_scope_labels[0]`
    app_explicit = _make_app(
        tmp_path / "explicit",
        prefix_rules=[{"label": "domain:ops", "prefix": "OPS"}],
        goal_catalog_cfg={
            "inline": _inline_catalog(),
            "require_track_label": True,
            "gate_scope_labels": ["scope:m1", "scope:m2"],
            "gate_track_label": "scope:m2",
        },
    )
    r_exp = app_explicit.dispatch(
        "POST",
        "/v1/projects/demo/tasks",
        raw_body=json.dumps({"title": "M2 gate", "labels": ["domain:ops"], "track": "gate"}).encode("utf-8"),
    )
    assert r_exp.status == 201, r_exp.body
    assert set(r_exp.body["task"]["context"]["labels"]) == {"domain:ops", "scope:m2"}
