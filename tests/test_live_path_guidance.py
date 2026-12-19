"""A copied prompt is a snapshot. Each live read follows the registered project."""
from dataclasses import replace
import json

import pytest

from dcp.cli.client import _LocalAppClient
from dcp.core.tasks.author_packet import read_author_packet
from dcp.harnesses import HarnessRegistry
from dcp.server.ui_protocol import request_for
from test_shared_non_exclusive_paths_and_lean_context import add, claim, make_app
from test_ui_path_coordination import board
from test_worker_goal_prompt_ui import _extract_prompt_config


def configure(app, **options):
    spec = app.projects.get("demo").spec
    app.projects.update_config(replace(spec, config={"tasks": options}))


def assert_surfaces(app):
    read = _LocalAppClient(app).request
    guide = read("GET", "/v1/projects/demo/guide")
    compact = read("GET", "/v1/projects/demo/guide?compact=true")
    worker = read_author_packet(read, "demo", "T")
    full = read_author_packet(read, "demo", "T", full=True)
    ui = _extract_prompt_config(board(app))
    instruction = worker["path_guidance"]
    assert instruction == full["path_guidance"]
    assert guide["path_capabilities"] == compact["path_capabilities"]
    texts = [guide["markdown"], compact["markdown"], ui["worker"]["auto"],
             ui["worker"]["targeted"], ui["goal"]["custom_template"]]
    for text in texts:
        assert instruction in text
        assert "--exclusive-paths" not in text and "src/generator-private" not in text
    assert "--exclusive-paths" not in json.dumps(worker)
    return guide, instruction


def test_live_changes_refresh_every_entry_without_rewriting_an_existing_lease(tmp_path):
    app = make_app(tmp_path)
    add(app.tasks, "T", "src/common")
    add(app.tasks, "old", "src/common")
    claim(app.tasks, "old")
    _, before = assert_surfaces(app)
    configure(app, path_mode="adaptive", parallel_paths=True, exclusive_path_prefixes=["src/generator-private"])
    guide, after = assert_surfaces(app)
    assert after != before and "同一文件" in after and "受保护路径仍须授权" in after
    assert guide["path_capabilities"]["exclusive_requests"]
    read = _LocalAppClient(app).request
    old = read_author_packet(read, "demo", "old")
    assert "沿用旧规则" in old["path_guidance"]
    assert app.tasks.get("demo", "old").reserved_paths == ("src/common",)
    assert not claim(app.tasks, "T").reserved_paths
    configure(app, path_mode="adaptive", parallel_paths=True)
    fresh, message = assert_surfaces(app)
    assert message == after and fresh["path_capabilities"]["exclusive_requests"] is False
    configure(app, path_mode="strict")
    current = read_author_packet(read, "demo", "T")
    assert "沿用旧规则" in current["path_guidance"] and "声明的" in current["path_guidance"]
    assert "普通文件可并行" not in current["path_guidance"]
    assert not app.tasks.get("demo", "T").reserved_paths


@pytest.mark.parametrize("mode", ["legacy", "strict", "read_only", "adaptive"])
def test_no_parallel_promise_for_non_parallel_projects(tmp_path, mode):
    app = make_app(tmp_path, {"tasks": {"path_mode": mode}})
    add(app.tasks, "T")
    guide, text = assert_surfaces(app)
    assert "普通文件可并行" not in text
    if mode == "read_only":
        assert "只读" in text and "dcp land" not in guide["markdown"]
        assert "claim" not in guide["commands"] and "land" not in guide["commands"]
        assert guide["repository_slug"] == "org/demo"


def test_headless_claim_rework_and_ui_use_the_current_instruction(tmp_path):
    app = make_app(tmp_path, {"tasks": {"path_mode": "adaptive", "parallel_paths": True}})
    add(app.tasks, "T", "src/common", "tests/conftest.py")
    finding = {"finding_id": "f", "file": "src/common", "detail": "missing check"}
    app.tasks.update_task_context("demo", "T", {
        "review_reject_count": 1, "locked_rework_findings": [finding],
        "last_acceptance_review": {"verdict": "reject", "findings": [finding]},
    })
    _, instruction = assert_surfaces(app)
    full = app.tasks.build_task_context("demo", "T")
    lock = full["rework_guidance"]["scope_lock_prompt"]
    assert "path_guidance" in lock and "owned_paths" not in lock
    captured = []

    class Runner:
        def run(self, *, prompt, **kwargs):
            captured.append(json.loads(prompt))
            return {"ok": True}

    registry = HarnessRegistry()
    registry.register(replace(registry.resolve("codex"), headless_run=Runner()))
    app.tasks.dispatch_ready("demo", registry=registry, request=_LocalAppClient(app).request, max_concurrent=1)
    packet, = captured
    assert packet["path_guidance"] == instruction and packet["paths"] == ["tests/conftest.py"]
    assert "exclusive_paths" not in packet and "reserved_paths" not in packet
    assert not app.tasks.active_leases("demo")
    caps = {"instruction": instruction, "exclusive_path_prefixes": ["src/generator-private"]}
    wire = request_for("board", {"active_project": {"path_capabilities": caps}})
    assert wire["data"]["active_project"]["path_capabilities"] == {"instruction": instruction}
