"""Browser-visible path facts are based on live operation results and exposure receipts."""
import json

import pytest

from dcp.cli import main
from dcp.server.routers.path_display import add_presentation, delivery_rows
from dcp.server.ui import render_task_details_html
from dcp.server.ui.prompt_templates import build_goal_prompt, build_worker_prompt
from dcp.server.ui.renderer import render
from dcp.server.ui_protocol import request_for
from test_parallel_land_lifecycle import ORIGINAL, SHARED, delivery
from test_shared_non_exclusive_paths_and_lean_context import add, claim, make_app
from test_worker_goal_prompt_ui import _extract_prompt_config


def detail(app, tid):
    r = app.dispatch("GET", f"/ui/api/projects/demo/tasks/{tid}/detail")
    assert r.status == 200, r.body
    return r.body


def board(app):
    response = app.dispatch("GET", "/ui/projects/demo", query={"view": "infra"})
    assert response.status == 200
    return response.raw_bytes.decode()


def test_handoff_candidate_and_verified_merge_are_distinct(delivery, capsys):
    d = delivery
    holder, author, oid = d.waiting()
    view = detail(d.app, "B")
    assert all(word in view["html"] for word in ("预计修改", "排他占用", "候选改动", "等待路径释放", SHARED))
    assert "实际合入" not in view["html"]
    assert view["task"]["owned_paths"] == ["src/right.py"]
    assert all(token not in json.dumps(view) for token in (author.claim_token, holder.claim_token))
    html = board(d.app)
    assert all(label in html for label in ("等待路径释放", "释放后自动重试", SHARED))
    assert author.claim_token not in html and holder.claim_token not in html
    assert main(["--db", str(d.app.db.path), "task", "context", "--project", "demo", "--id", "B"]) == 0
    packet = json.loads(capsys.readouterr().out)["context"]
    assert packet["paths"] == view["task"]["owned_paths"]
    assert not {"path_info", "reserved_paths", "active_other_leases"} & packet.keys()
    d.release(holder, SHARED)
    assert "重新核对路径" in detail(d.app, "B")["html"]
    assert "等待路径释放" not in board(d.app)
    assert d.run(oid).state == "succeeded"
    done = detail(d.app, "B")["html"]
    assert all(v in done for v in ("实际合入", SHARED, d.tip()[:10]))
    assert all(v not in done for v in ("等待路径释放", "重新核对路径", "候选改动"))


def test_failed_merge_targets_author_and_disappears_on_reclaim(delivery):
    d = delivery
    holder, author, oid = d.waiting()
    other = d.commit("left", {SHARED: ORIGINAL.replace("value = 0", "value = 42")})
    assert d.run(d.submit(holder, other)).state == "succeeded"
    assert d.run(oid).state == "failed"
    for html in (detail(d.app, "B")["html"], board(d.app)):
        assert "等待作者解决冲突" in html and "整合双方改动" in html and SHARED in html
        assert author.claim_token not in html
    assert d.app.tasks.get("demo", "B").state == "claimed"
    d.app.tasks.requeue_task("demo", "B", expected_claim_token=author.claim_token)
    d.app.tasks.claim_task("demo", "B", owner_thread="next", harness="human")
    assert "等待作者解决冲突" not in detail(d.app, "B")["html"]


def test_observers_are_advisory_and_do_not_change_task_or_receipts(tmp_path):
    app = make_app(tmp_path, {"tasks": {"path_mode": "adaptive", "shared_non_exclusive_paths": ["shared"]}})
    add(app.tasks, "T", "src/base.py", "shared/a.py")
    task = claim(app.tasks, "T")
    base_version = app._compute_board_revision("demo")
    additions = [f"src/test_{idx}.py" for idx in range(7)] + ["src/<new>.py"]
    app.tasks.observe_paths("demo", "T", claim_token=task.claim_token, paths=additions, added_paths=additions)
    version = app._compute_board_revision("demo")
    assert version != base_version
    response = detail(app, "T")
    html = response["html"]
    assert response["task"]["owned_paths"] == list(task.owned_paths)
    assert "排他占用" in html and "共享预留" in html and "自动发现" in html
    assert "其余 5 条路径" in html and "&lt;new&gt;" in html and "<new>" not in html
    assert "尚未核验" in html and "未知" in html and "实际合入" not in html
    app.tasks.observe_paths("demo", "T", claim_token=task.claim_token, paths=[], added_paths=[])
    assert app._compute_board_revision("demo") != version
    assert "自动发现" not in detail(app, "T")["html"]
    assert app.tasks.get("demo", "T") == task
    assert app.db.kv_get("demo", "compound", "telemetry") is None


@pytest.mark.parametrize("mode,expected", [
    ("adaptive", "DCP 在交付时自动检查"), ("strict", "声明的 `paths` 范围内"), ("read_only", "当前项目只读"),
])
def test_worker_and_goal_prompts_follow_advertised_capability_only(tmp_path, mode, expected):
    app = make_app(tmp_path, {"tasks": {"path_mode": mode}})
    add(app.tasks, "T")
    config = _extract_prompt_config(board(app))
    for template in (config["worker"]["auto"], config["worker"]["targeted"], config["goal"]["custom_template"]):
        assert expected in template and "owned_paths" not in template and "reserved_paths" not in template
        assert "acquire-paths" not in template and "delivery_scope" not in template
        if mode == "read_only":
            assert "dcp land" not in template and "dcp task claim" not in template
    for builder in (build_goal_prompt, build_worker_prompt):
        assert "自动检查" not in builder("demo", path_capabilities={"mode": "adaptive"})
        assert "自动检查" not in builder("demo")


def test_untrusted_or_stale_summary_and_private_ui_compatibility(tmp_path):
    app = make_app(tmp_path)
    add(app.tasks, "T")
    app.tasks.complete_task("demo", "T", summary={"changed_files": ["unconfirmed.py"],
                      "commit_sha": "e" * 40, "changed_files_complete": True})
    assert "未知，缺少可核验" in detail(app, "T")["html"]
    operation = {"kind": "deliver", "state": "queued", "authority": {"mode": "declarative_land"},
                 "payload": {"claim_token": "PRIVATE"}, "result": {
                     "path_wait": {"status": "waiting", "retries": 2, "owner_gen": 12},
                     "path_conflict": {"path": "src/app.py", "holder_task_id": "X", "next_action": "PRIVATE"}}}
    project = {"project_id": "demo", "path_capabilities": {"mode": "adaptive", "automatic_delivery": True,
                                                          "private": "PRIVATE"}}
    wire = request_for("board", {"active_project": project, "operations": delivery_rows([operation])})
    assert "PRIVATE" not in json.dumps(wire) and "owner_gen" not in json.dumps(wire)
    assert wire["protocol"] == 1 and wire["data"]["operations"][0]["path_progress"]["holder"] == "X"
    assert wire["data"]["active_project"]["path_capabilities"]["automatic_delivery"]
    legacy = {"t": {"task_id": "legacy", "title": "Existing task", "state": "claimed",
                    "owned_paths": ["src/a.py"], "reserved_paths": ["src/a.py"]},
              "active_pid": "demo", "task_state_map": {}}
    assert "当前预留" in render("detail", request_for("detail", legacy)["data"])


def test_exposure_provenance_comes_from_receipt_only():
    task = {"task_id": "T", "title": "Document", "state": "claimed", "owned_paths": ["docs"]}
    receipt = {"presentation": {"source": "observation"}, "mounts": [
        {"id": "contract", "domain": "web", "title": "Check status", "path": "docs/contract.md",
         "matched_paths": ["src/web.py"], "check": "Check retries", "match_basis": "anchor"}],
        "exposures": {"initial": {"presentation": {"source": "opening"}},
                      "contract": {"presentation": {"source": "observation"}}}}
    add_presentation(task, receipt)
    html = render_task_details_html(task, active_pid="demo", task_state_map={})
    for value in ("工作树补充", "开工提示", "首次展示记录", "回放", "代码锚点", "src/web.py", "web"):
        assert value in html


def test_operation_holder_never_becomes_a_task_link():
    from dcp.server.ui.path_progress import progress_files
    info = {"status": "waiting", "holder": "operation:land:<id>", "path": "src/app.py"}
    html = progress_files(info, link=lambda *_: pytest.fail("operation is not a task"))
    assert "交付操作" in html and "land:&lt;id&gt;" in html and "src/app.py" in html
