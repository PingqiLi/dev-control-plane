"""End-to-end tests for bidirectional task contract context on parallel merge/integration conflicts."""

from __future__ import annotations

from argparse import Namespace
import json

from dcp.cli.client import _LocalAppClient
from dcp.cli.land_receipt import describe_operation
from dcp.core import TaskSpec
from dcp.core.tasks.author_packet import read_author_packet
from dcp.server import WorkerPool
from test_land_fencing import _git, _init_bare_and_work, _push_branch_commit
from test_path_scope_option_c import _land, _setup_app


def _cli_args():
    return Namespace(url=None, token=None, json=True)


def _execute(app, claim, head, **kw):
    receipt = _land(app, claim, head, **kw)
    assert receipt.status == 202, receipt.body
    assert WorkerPool(app).run_once(run_maintenance=False)
    return app.ops.get("demo", receipt.body["operation"]["operation_id"])


def test_parallel_merge_conflict_exposes_intervening_task_contract_everywhere(tmp_path):
    bare, work, base = _init_bare_and_work(tmp_path)
    base = _push_branch_commit(work, base, "main", {"app.py": "MODE = 'legacy'\n"}, "seed")
    head_a = _push_branch_commit(work, base, "task-a", {"app.py": "MODE = 'alpha'\nALPHA = True\n"}, "task a")
    head_b = _push_branch_commit(work, base, "task-b", {"app.py": "MODE = 'beta'\nBETA = True\n"}, "task b")

    cfg = {
        "tasks": {"parallel_paths": True, "path_mode": "adaptive"},
        "verify": {
            "executor": "local_sandbox",
            "repo_path": str(bare),
            "commands": [{"name": "check", "cmd": ["python3", "-c", "import app; assert hasattr(app, 'MODE')"]}],
        },
        "merge": {"strategy": "squash", "target_branch": "main", "local_only": True},
    }
    app = _setup_app(tmp_path, bare, extra_cfg=cfg)
    app.tasks.add_task(
        "demo",
        TaskSpec(
            "T-A",
            "Enable alpha runtime flag",
            owned_paths=("app.py",),
            acceptance=("Keep ALPHA=True exported in app.py", "Do not drop MODE constant"),
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            "T-B",
            "Enable beta runtime flag",
            owned_paths=("app.py",),
            acceptance=("Keep BETA=True exported in app.py",),
        ),
    )

    claim_a = app.tasks.claim_task("demo", "T-A", owner_thread="dev-a", harness="codex")
    claim_b = app.tasks.claim_task("demo", "T-B", owner_thread="dev-b", harness="codex")

    op_a = _execute(app, claim_a, head_a)
    assert op_a.state == "succeeded", op_a.result
    landed_a_sha = _git(bare, "rev-parse", "main")

    # T-B now conflicts with T-A on app.py.
    op_b = _execute(app, claim_b, head_b)
    assert op_b.state == "failed"
    assert op_b.result["error_code"] == "merge_conflict"

    # 1) Operation receipt carries full intervening task contract without leaking claim_token.
    cc = op_b.result["conflict_context"]
    assert cc["live_base_sha"] == landed_a_sha
    assert len(cc["intervening_tasks"]) == 1
    peer = cc["intervening_tasks"][0]
    assert peer["task_id"] == "T-A"
    assert peer["title"] == "Enable alpha runtime flag"
    assert "Keep ALPHA=True exported in app.py" in peer["acceptance_criteria"]
    assert "app.py" in peer["delivered_paths"]
    assert claim_b.claim_token not in json.dumps(op_b.result)

    # 2) Merge conflict recovery & inbox notice carry intervening_tasks.
    rec = op_b.result["recovery"]
    assert rec["kind"] == "resolve_merge_conflict"
    assert rec["intervening_tasks"][0]["task_id"] == "T-A"
    assert "Keep ALPHA=True exported in app.py" in rec["intervening_tasks"][0]["acceptance_criteria"]
    inbox = app.coordination.list_inbox("demo", target_owner_thread="dev-b", target_harness="codex")
    conflict_msgs = [m for m in inbox if m["from_principal"] == "dcp:merge-conflict"]
    assert conflict_msgs
    full_msg = app.coordination.read_message("demo", conflict_msgs[0]["message_id"])
    msg_body = json.loads(full_msg["body"])
    assert msg_body["intervening_tasks"][0]["task_id"] == "T-A"
    assert claim_b.claim_token not in full_msg["body"]

    # 3) CLI land/status receipt formatter preserves conflict_context.
    cli_receipt = {"operation": op_b.to_dict()}
    describe_operation(_cli_args(), "demo", cli_receipt)
    assert cli_receipt["conflict_context"]["intervening_tasks"][0]["task_id"] == "T-A"
    assert cli_receipt["recovery"]["kind"] == "resolve_merge_conflict"

    # 4) Author task context exposes delivery_conflict directly while claim is active.
    client = _LocalAppClient(app)
    packet = read_author_packet(client.request, "demo", "T-B")
    dc = packet["delivery_conflict"]
    assert dc["operation_id"] == op_b.operation_id
    assert dc["error_code"] == "merge_conflict"
    assert dc["intervening_tasks"][0]["task_id"] == "T-A"
    assert "Keep ALPHA=True exported in app.py" in dc["intervening_tasks"][0]["acceptance_criteria"]

    # 5) Reconcile both behaviors on latest main and land -> delivery_conflict clears cleanly.
    _git(work, "fetch", "origin")
    resolved_head = _push_branch_commit(
        work,
        landed_a_sha,
        "task-b-resolved",
        {"app.py": "MODE = 'alpha+beta'\nALPHA = True\nBETA = True\n"},
        "reconcile alpha and beta",
    )
    op_b2 = _execute(app, claim_b, resolved_head)
    assert op_b2.state == "succeeded", op_b2.result
    packet_after = read_author_packet(client.request, "demo", "T-B")
    assert "delivery_conflict" not in packet_after
    final_src = _git(bare, "show", "main:app.py")
    assert "ALPHA = True" in final_src and "BETA = True" in final_src


def test_cross_file_integration_check_failure_exposes_intervening_task_contract(tmp_path):
    bare, work, base = _init_bare_and_work(tmp_path)
    base = _push_branch_commit(
        work,
        base,
        "main",
        {"left.py": "LIMIT = 0\n", "right.py": "USAGE = 0\n"},
        "seed",
    )
    head_a = _push_branch_commit(work, base, "task-a", {"left.py": "LIMIT = 1\n"}, "set limit")
    head_b = _push_branch_commit(work, base, "task-b", {"right.py": "USAGE = 2\n"}, "raise usage")

    cfg = {
        "tasks": {"parallel_paths": True, "path_mode": "adaptive"},
        "verify": {
            "executor": "local_sandbox",
            "repo_path": str(bare),
            "commands": [
                {
                    "name": "invariant",
                    "cmd": ["python3", "-c", "import left, right; assert left.LIMIT == 0 or right.USAGE <= left.LIMIT"],
                }
            ],
        },
        "merge": {"strategy": "squash", "target_branch": "main", "local_only": True},
    }
    app = _setup_app(tmp_path, bare, extra_cfg=cfg)
    app.tasks.add_task(
        "demo",
        TaskSpec(
            "T-LIMIT",
            "Enforce strict budget limit of 1",
            owned_paths=("left.py",),
            acceptance=("Set left.LIMIT=1 so combined usage never exceeds 1",),
        ),
    )
    app.tasks.add_task(
        "demo",
        TaskSpec(
            "T-USAGE",
            "Increase worker usage",
            owned_paths=("right.py",),
            acceptance=("Keep usage within active budget",),
        ),
    )

    claim_a = app.tasks.claim_task("demo", "T-LIMIT", owner_thread="dev-a", harness="codex")
    claim_b = app.tasks.claim_task("demo", "T-USAGE", owner_thread="dev-b", harness="codex")
    assert _execute(app, claim_a, head_a).state == "succeeded"

    # Cross-file semantic conflict: no Git text conflict, but combined tree fails invariant check.
    op_b = _execute(app, claim_b, head_b)
    assert op_b.state == "failed"
    assert op_b.result["error_code"] == "integration_check_failed"
    cc = op_b.result["conflict_context"]
    assert cc["intervening_tasks"][0]["task_id"] == "T-LIMIT"
    assert "Set left.LIMIT=1 so combined usage never exceeds 1" in cc["intervening_tasks"][0]["acceptance_criteria"]

    cli_receipt = {"operation": op_b.to_dict()}
    describe_operation(_cli_args(), "demo", cli_receipt)
    assert cli_receipt["recovery"]["kind"] == "resolve_integration_conflict"
    assert cli_receipt["conflict_context"]["intervening_tasks"][0]["task_id"] == "T-LIMIT"

    packet = read_author_packet(_LocalAppClient(app).request, "demo", "T-USAGE")
    assert packet["delivery_conflict"]["error_code"] == "integration_check_failed"
    assert packet["delivery_conflict"]["intervening_tasks"][0]["task_id"] == "T-LIMIT"


def test_non_dcp_intervening_commit_is_reported_under_intervening_commits(tmp_path):
    bare, work, base = _init_bare_and_work(tmp_path)
    base = _push_branch_commit(work, base, "main", {"app.py": "X = 1\n"}, "seed")
    head_b = _push_branch_commit(work, base, "task-b", {"app.py": "X = 2\n"}, "task b")
    _push_branch_commit(work, base, "main", {"app.py": "X = 99\n"}, "manual hotfix on main")

    cfg = {
        "tasks": {"parallel_paths": True, "path_mode": "adaptive"},
        "verify": {
            "executor": "local_sandbox",
            "repo_path": str(bare),
            "commands": [{"name": "check", "cmd": ["python3", "-c", "print('ok')"]}],
        },
        "merge": {"strategy": "squash", "target_branch": "main", "local_only": True},
    }
    app = _setup_app(tmp_path, bare, extra_cfg=cfg)
    app.tasks.add_task("demo", TaskSpec("T-B", "Update X", owned_paths=("app.py",)))
    claim_b = app.tasks.claim_task("demo", "T-B", owner_thread="dev-b", harness="codex")

    op_b = _execute(app, claim_b, head_b)
    assert op_b.state == "failed" and op_b.result["error_code"] == "merge_conflict"
    cc = op_b.result["conflict_context"]
    assert cc["intervening_tasks"] == []
    assert len(cc["intervening_commits"]) == 1
    assert cc["intervening_commits"][0]["subject"] == "manual hotfix on main"
