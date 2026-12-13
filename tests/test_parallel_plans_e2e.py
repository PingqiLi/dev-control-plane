"""Verify ordinary same-plan development, explicit leases and rendered guidance."""

import json

from dcp.server.ui_protocol import request_for
from test_parallel_delivery_e2e import smoke
from test_shared_non_exclusive_paths_and_lean_context import add, claim, make_app
from test_ui_path_coordination import board, detail
from test_worker_goal_prompt_ui import _extract_prompt_config


def test_planned_same_file_uses_git_and_defers_only_for_an_explicit_holder():
    receipt = smoke["exercise"](parallel_plans=True)
    assert receipt["status"] == "passed"
    assert receipt["commands"] == {"task claim": 13, "task context": 13, "land": 15}
    assert receipt["overlap"] == {
        "authors": 2, "leases": 0, "attempts_after_advance": 1, "combined_ci": True,
    }
    assert receipt["exclusive"] == {"resumed_after_restart": 1, "checks_while_waiting": 0}
    assert receipt["author_path_commands"] == receipt["spec_acknowledgements"] == 0
    assert receipt["conflict_ci_runs"] == 0
    assert receipt["merged_formats"] == ["core", "csv", "pdf"]
    assert receipt["add_collision"] and receipt["strict_rollback"] and receipt["guarded_combination"]
    assert receipt["totals"]["task_messages"] == 2 and receipt["totals"]["merge_intents"] == 12


def test_board_separates_plans_from_live_exclusivity_and_keeps_prompts_light(tmp_path):
    config = {"tasks": {"path_mode": "adaptive", "parallel_paths": True,
                        "exclusive_path_prefixes": ["src/only.py"]}}
    app = make_app(tmp_path, config)
    try:
        for tid in ("A", "B"):
            add(app.tasks, tid, "src/shared.py")
        first = claim(app.tasks, "A")
        other = app.tasks.claim_task("demo", "B", owner_thread="B", harness="human",
                                     exclusive_paths=["src/only.py"])
        free = detail(app, "A")
        held = detail(app, "B")
        assert free["task"]["owned_paths"] == held["task"]["owned_paths"] == ["src/shared.py"]
        for view in (free, held):
            assert "填写计划不会自动锁定文件" in view["html"]
            assert first.claim_token not in json.dumps(view) and other.claim_token not in json.dumps(view)
            assert "等待路径释放" not in view["html"] and "共享预留" not in view["html"]
        assert "暂无排他占用" in free["html"] and "src/only.py" not in free["html"]
        assert "暂无排他占用" not in held["html"] and "src/only.py" in held["html"]
        html = board(app)
        assert html.count("新认领的任务可并行修改普通文件") == 2
        assert "排他占用的代码路径" in html and "进行中的任务会锁定" not in html
        leases = html.split("排他占用的代码路径", 1)[1].split("</section>", 1)[0]
        assert "src/only.py" in leases and "src/shared.py" not in leases
        prompts = _extract_prompt_config(html)
        for text in (prompts["worker"]["auto"], prompts["worker"]["targeted"], prompts["goal"]["custom_template"]):
            assert "普通文件可并行修改" in text and "受保护路径仍须授权" in text
            assert "release-paths" not in text and "task ack" not in text
        caps = {"mode": "adaptive", "automatic_delivery": True, "parallel_paths": True, "private": "hidden"}
        wire = request_for("board", {"active_project": {"path_capabilities": caps}})
        projected = wire["data"]["active_project"]["path_capabilities"]
        assert projected["parallel_paths"] is True and "private" not in projected
    finally:
        app.db.close()


def test_existing_project_keeps_reservation_language(tmp_path):
    app = make_app(tmp_path, {"tasks": {"path_mode": "adaptive"}})
    try:
        add(app.tasks, "A", "src/shared.py")
        claim(app.tasks, "A")
        doc = board(app)
        assert "新认领的任务可并行修改普通文件" not in doc
        assert "普通文件可并行修改" not in _extract_prompt_config(doc)["worker"]["auto"]
        html = detail(app, "A")["html"]
        assert "填写计划不会自动锁定文件" not in html
        assert "排他占用" in html and "暂无排他占用" not in html
    finally:
        app.db.close()
