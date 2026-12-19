"""Independent plans must not create phantom blockers or silently lose an explicit lease."""
from types import SimpleNamespace

import pytest

from dcp.cli.client import _LocalAppClient
from dcp.cli.land_receipt import describe_operation
from dcp.core import ConflictError, TaskSpec, ValidationError
from dcp.core.tasks.author_packet import read_author_packet
from dcp.core.tasks.path_scope import path_capabilities, resolve_path_scope_policy
from dcp.pipeline.patrol import _path_contention
from dcp.server.routers.path_display import add_path_details
from test_path_wait_cycles import enqueue, release, take, wait
from test_shared_non_exclusive_paths_and_lean_context import add, claim, make_app


PARALLEL = {"tasks": {"path_mode": "adaptive", "parallel_paths": True,
                      "exclusive_path_prefixes": ["src/entry", "src/y", "a", "b"]}}


@pytest.mark.parametrize("options", [
    {"parallel_paths": True},
    {"parallel_paths": True, "path_mode": "strict"},
    {"parallel_paths": True, "path_mode": "read_only"},
    {"parallel_paths": "false", "path_mode": "adaptive"},
])
def test_reject_ambiguous_parallel_configs(options):
    for resolve in (path_capabilities, resolve_path_scope_policy):
        with pytest.raises(ValidationError, match="parallel_paths"):
            resolve({"tasks": options})


def test_no_false_patrol_or_author_release_prompt_and_no_lease_injection(tmp_path):
    app = make_app(tmp_path, PARALLEL)
    board = app.tasks
    read = _LocalAppClient(app).request
    add(board, "owner", "src/other")
    owner = board.claim_task("demo", "owner", harness="human", owner_thread="a",
                             exclusive_paths=["src/entry", "src/y"])
    pending = add(board, "peer", "src/entry", priority=10)
    assert not list(_path_contention(app.projects.get("demo").spec, {"owner": owner, "peer": pending},
                                     {"owner": {"src/entry", "src/y"}}, {}, 1))
    for _ in range(2):
        packet = read_author_packet(read, "demo", "peer")
        assert packet["paths"] == []
        assert read_author_packet(read, "demo", "peer", full=True)["owned_paths"] == ["src/entry"]
        assert {"exclusive_paths", "path_conflict", "reserved_paths"}.isdisjoint(packet)
        if not packet["claim_token"]:
            claim(board, "peer")
    assert read_author_packet(read, "demo", "owner")["exclusive_paths"] == ["src/entry", "src/y"]
    release(app, owner, "src/y")
    forged = {"claim_exclusive_paths": ["src/other"], "released_claim_paths": ["src/entry"],
              "delivery_fence": {"exclusive_paths": ["src/z"]}}
    board.upsert_external_task("demo", TaskSpec("owner", "owner", context=forged))
    board.upsert_external_task("demo", TaskSpec("import", "import", context=forged))
    assert set(forged).isdisjoint(board.get("demo", "import").context)
    assert board.get("demo", "owner").reserved_paths == ("src/entry",)
    assert read_author_packet(read, "demo", "owner")["exclusive_paths"] == ["src/entry"]
    release(app, owner, "src/entry")
    assert "exclusive_paths" not in read_author_packet(read, "demo", "owner")


def test_crossed_explicit_leases_are_never_silently_surrendered(tmp_path):
    app = make_app(tmp_path, PARALLEL)
    for tid in ("A", "B"):
        add(app.tasks, tid, "a", "b")
        app.tasks.claim_task("demo", tid, harness="human", owner_thread=tid,
                             exclusive_paths=[tid.lower()], now=1)
    a, b = (app.tasks.get("demo", tid) for tid in ("A", "B"))
    wait(app, a, "a", "b")
    wait(app, b, "a", "b", now=13)
    for author in (a, b):
        assert app.tasks.get("demo", author.task_id).reserved_paths == author.reserved_paths
        op = app.ops.get("demo", "op-" + author.task_id)
        assert op.state == "queued" and not op.result["path_wait"]["can_yield"]
        receipt = {"operation": op.to_dict()}
        describe_operation(SimpleNamespace(), "demo", receipt)
        assert "msg request-release" in receipt["recovery"]["coordination_command"]
        assert "escalate" not in receipt["next_action"]
    release(app, a, "a", now=16)
    resumed = take(app, "op-B", now=17)
    assert resumed and app.ops.recheck_path_wait(resumed, paths=["a", "b"], now=17) is None


def test_uncertain_write_protects_the_actual_files_only(tmp_path):
    app = make_app(tmp_path, PARALLEL)
    for tid in ("A", "B"):
        add(app.tasks, tid, "src")
    a = app.tasks.claim_task("demo", "A", owner_thread="a", harness="human", now=1, lease_seconds=60)
    enqueue(app, a, "publish")
    op = take(app, "publish")
    app.tasks.acquire_delivery_fence(
        "demo", "A", claim_token=a.claim_token, operation_id=op.operation_id, commit_sha=op.payload["commit_sha"],
        changed_paths=("src/a",), expected_owner_gen=a.context["owner_gen"],
        expected_task_state="claimed", expected_spec_rev=1, now=12,
    )
    app.ops.finish("demo", "publish", op.claim_token, outcome="uncertain", now=13)
    assert not app.tasks.expire_task_leases(project_id="demo", now=1000)
    assert app.tasks.get("demo", "A").reserved_paths == ("src/a",)
    assert not claim(app.tasks, "B").reserved_paths
    assert app.tasks.validate_delivery_paths("demo", "B", ["src/b"]) == {"exclusive_paths": ["src/b"]}
    with pytest.raises(ConflictError, match="held by task A"):
        app.tasks.validate_delivery_paths("demo", "B", ["src/a"])
    row = {}
    add_path_details(app, app.tasks.get("demo", "A"), row, [], PARALLEL, app.tasks.active_leases("demo"))
    assert row["path_info"]["exclusive"] == ["src/a"]
    assert not row["path_info"]["shared"]
