"""A local HTTP exercise of the public client and the ordinary delivery worker."""

from pathlib import Path
import runpy

import pytest


smoke = runpy.run_path(str(Path(__file__).parents[1] / "scripts/parallel_delivery_smoke.py"))


def test_real_authors_and_worker_without_path_maintenance():
    receipt = smoke["exercise"]()
    assert receipt["status"] == "passed"
    assert receipt["commands"] == {"task claim": 11, "task context": 11, "land": 13}
    assert receipt["author_path_commands"] == receipt["spec_acknowledgements"] == 0
    assert receipt["expansion_files"] == 12
    assert receipt["cycle"] == {
        "authors": 2,
        "checks_while_waiting": 0,
        "resumed": 2,
        "preserved_changes": 4,
    }
    assert receipt["conflict_ci_runs"] == 0
    assert receipt["merged_formats"] == ["core", "csv", "pdf"]
    assert receipt["add_collision"] and receipt["strict_rollback"] and receipt["guarded_combination"]
    assert receipt["totals"]["task_messages"] == 2 and receipt["totals"]["merge_intents"] == 10


@pytest.mark.parametrize("state", ["cancel", "replace"])
def test_cancelled_or_superseded_wait_cannot_publish(tmp_path, state):
    demo = smoke["Rehearsal"](tmp_path)
    try:
        demo.claim("BLOCKER", "one.txt")
        author = demo.claim("WRITER", "two.txt")
        before = demo.tip()
        demo.commit(author, {"one.txt": "must not publish"})
        oid = demo.submit(author)
        waiting = demo.run(oid)
        assert (
            waiting.state == "queued" and waiting.result["path_conflict"]["holder_task_id"] == "BLOCKER"
        )
        if state == "cancel":
            demo.app.ops.request_cancel("demo", oid)
        else:
            demo.commit(author, {"one.txt": "0", "two.txt": "2"})
            replacement = demo.submit(author)
        assert demo.app.ops.get("demo", oid).state == "cancelled"
        assert demo.tip() == before
        if state == "replace":
            assert demo.run(replacement).state == "succeeded"
            assert smoke["git"](demo.repo, "show", "main:two.txt") == "2"
        assert smoke["git"](demo.repo, "show", "main:one.txt") == "0"
        assert demo.counts()["task_messages"] == 0
    finally:
        demo.close()
