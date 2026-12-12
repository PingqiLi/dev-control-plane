import json
import subprocess

import pytest

from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.server import ControlPlaneApp


@pytest.fixture
def board(tmp_path):
    app = ControlPlaneApp(StateDB(tmp_path / "tasks.db"))
    for pid in ("demo", "other"):
        app.projects.register(ProjectSpec.from_dict({"project_id": pid, "provider": "local"}))
    return app.tasks


def add(board, tid, label, pid="demo"):
    board.add_task(pid, TaskSpec(tid, tid, labels=(label,), owned_paths=(f"src/{tid}.py",),
                                acceptance=("Must pass `tests/report.py`",)))
    return board.claim_task(pid, tid, owner_thread=tid, harness="codex")


def projection(board, tid):
    return board.build_task_context("demo", tid, author_view=True).get("interface_contracts")


def test_cross_file_conflict_on_both_sides(board):
    producer = add(board, "P", "provides:report@v1")
    consumer = add(board, "C", "consumes:report@v2")
    add(board, "X", "provides:report@v1", "other")
    for tid, peer in (("P", consumer), ("C", producer)):
        view = projection(board, tid)
        row, = view["peers"]
        assert row["task_id"] == peer.task_id and row["risk"] == "version_mismatch"
        assert "tests/report.py" in row["references"] and peer.claim_token not in json.dumps(view)
    board.update_task("demo", "C", labels=["consumes:report@v1"])
    assert projection(board, "P")["peers"][0]["risk"] == "compatible"
    before = projection(board, "C")["fingerprint"]
    board.append_task_note("demo", "P", text="working")
    board.update_task("demo", "P", add_labels=["other"])
    assert projection(board, "C")["fingerprint"] == before
    board.update_task("demo", "P", acceptance=["Changed output"])
    assert projection(board, "C")["fingerprint"] != before
    board.update_task("demo", "P", remove_labels=["provides:report@v1"])
    assert projection(board, "C")["missing_providers"] == ["report"]
    assert projection(board, "P") is None


def test_two_writers_and_completed_provider(board):
    p = add(board, "P", "provides:report@v1")
    add(board, "Q", "provides:report@v1")
    assert projection(board, "P")["peers"][0]["risk"] == "multiple_providers"
    board.complete_task("demo", "P", expected_claim_token=p.claim_token, summary={"commit_sha": "a" * 40})
    assert not projection(board, "Q")["peers"]
    add(board, "C", "consumes:report@v1")
    rows = projection(board, "C")["peers"]
    assert {r["task_id"] for r in rows} == {"Q", "P"}
    assert next(r for r in rows if r["task_id"] == "P")["commit_sha"] == "a" * 40


def test_claim_snapshot_is_stable_until_new_owner(board, tmp_path):
    from dcp.cli.workspace_guard import bind_task_claim, read_local_claim_state
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    add(board, "P", "provides:report@v1")
    add(board, "C", "consumes:report@v1")
    def bind():
        packet = board.build_task_context("demo", "C", author_view=True)
        assert bind_task_claim("demo", packet, cwd=tmp_path, explicit=True)
        return read_local_claim_state(tmp_path)["interface_snapshot"]
    snapshot = bind()
    board.update_task("demo", "P", acceptance=["revision"])
    assert projection(board, "C")["fingerprint"] != snapshot["fingerprint"]
    assert bind() == snapshot
    board.requeue_task("demo", "C")
    board.claim_task("demo", "C", owner_thread="new", harness="codex")
    assert bind() != snapshot


def test_malformed_or_unlabelled_not_guessed(board):
    add(board, "T", "domain:core")
    assert projection(board, "T") is None
    board.update_task("demo", "T", labels=["consumes:report"])
    assert projection(board, "T")["status"] == "unknown"


def test_snapshot_compares_claim_and_ignores_unrelated_changes(board):
    from dcp.cli.contract_snapshot import snapshot, compare_interfaces
    add(board, "P", "provides:report@v1")
    add(board, "C", "consumes:report@v1")
    def context():
        return board.build_task_context("demo", "C", author_view=True)
    first = context()
    binding = {k: first[k] for k in ("project_id", "task_id", "claim_token", "claimed_at")}
    binding["interface_snapshot"] = snapshot(first["interface_contracts"])
    assert compare_interfaces(binding, context())["status"] == "unchanged"
    assert compare_interfaces({**binding, "claim_token": "stale"}, context())["status"] == "unknown"
    board.update_task("demo", "C", remove_labels=["consumes:report@v1"])
    assert compare_interfaces(binding, context())["status"] == "changed"


def test_limit_does_not_silently_assert_compatibility(board, monkeypatch):
    from dcp.core.tasks import interface_contracts
    monkeypatch.setattr(interface_contracts, "_LIMIT", 1)
    add(board, "P", "provides:report@v2")
    add(board, "Q", "provides:report@v1")
    add(board, "C", "consumes:report@v2")
    view = projection(board, "C")
    assert view["truncated"] and view["status"] == "unknown"
