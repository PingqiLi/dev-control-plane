"""Cross-surface checks using local transports, real Git, and isolated verification."""
import json
import os
from pathlib import Path
import time

import pytest

from dcp.cli.workspace_guard import read_local_claim_state
from dcp.core import StateDB, TaskSpec
from dcp.server import ControlPlaneApp, worker
from test_compound_author_checks import write_card
from test_day0_quickstart import clean, checkout, cli, git
from test_land_fencing import _git, _init_bare_and_work, _make_project, _push_branch_commit
from test_pre_land_gated_review import candidate, gated, land
from test_pre_land_shadow_review import run, submit


def record(name, data):
    # The standalone replay supplies its own temporary output directory.
    if directory := os.environ.get("REWORK_REPLAY_OUTPUT"):
        (Path(directory) / (name + ".json")).write_text(json.dumps(data, sort_keys=True))


GOOD = "targets = {'prod', 'stage'}\ndef recover(items): return []\n"
EXAMPLES = {
    "missing_entry": GOOD.replace(", 'stage'", ""),
    "recovery_residue": GOOD.replace("return []", "return items"),
    "clean": GOOD,
}


@pytest.mark.parametrize("case", EXAMPLES)
@pytest.mark.parametrize("early", [False, True], ids=["baseline", "prevention"])
def test_paired_delivery(gated, monkeypatch, case, early):
    app, spec, bare, work, base, initial = gated
    verify = spec.config["verify"]
    verify["commands"] = [
        {"name": "contract", "cmd": ["python3", "-c",
            "from service import targets, recover; assert 'stage' in targets; assert recover([1]) == []"]},
        {"name": "suite", "stage": 1, "cmd": ["python3", "-c", "import service"]},
    ]
    if early:
        verify["before_review"] = ["contract"]
    app.projects.update_config(spec)
    calls = []

    def review(workdir, **kwargs):
        source = (workdir / "service.py").read_text()
        calls.append(source)
        if source == GOOD:
            return {"verdict": "pass"}
        return {"verdict": "reject", "findings": [
            {"severity": "major", "location": "service.py:1", "detail": case, "confidence": .98}]}

    monkeypatch.setattr(worker, "run_pre_land_candidate_review", review)
    head = _push_branch_commit(work, initial, "work", {"service.py": EXAMPLES[case]}, "candidate")
    bad = case != "clean"
    started = time.monotonic()
    before = False
    rejected = False
    if early:
        probe = run(app, submit(app, head, "verify", mode="precheck", aggregate_key="task:T", base_sha=base))
        assert probe.result["is_authoritative_ci"] is False
        before = probe.state == "failed"
        assert before == bad
        assert _git(bare, "rev-parse", "main") == base
        assert not app.verifier.find_passing("demo", commit_sha=head)
    else:
        first = land(app, head)
        rejected = first.error == "pre_land_review_rejected"
        assert rejected == bad
        if rejected:
            assert _git(bare, "rev-parse", "main") == base
    if bad:
        head = _push_branch_commit(work, head, "work", {"service.py": GOOD}, "repair")
    final = land(app, head) if early or rejected else first
    assert final.state == "succeeded", final.error
    assert final.result["task_completion"]["state"] == "done"
    assert _git(bare, "show", "main:service.py") == GOOD.strip()
    assert len(calls) == 1 + int(rejected)
    receipt = submit(app, head, task_id="T")
    assert receipt["operation_id"] == final.operation_id
    assert len(calls) == 1 + int(rejected)
    arm = "prevention" if early else "baseline"
    record(f"{arm}-{case}", {
        "arm": arm, "case": case, "caught_before_land": int(before),
        "formal_resubmissions": int(rejected), "candidate_repairs": int(bad),
        "review_rejections": int(rejected), "review_calls": len(calls),
        "misses": int(bad and not (before or rejected)), "false_blocks": int(not bad and (before or rejected)),
        "elapsed_s": round(time.monotonic() - started, 3),
    })


def test_after_reject_context_is_intervention(tmp_path, monkeypatch):
    bare, work, base = _init_bare_and_work(tmp_path)
    card = write_card(work, "a")
    base = _push_branch_commit(work, base, "main", {
        str(card.relative_to(work)): card.read_text(), "src/one.py": "value = 1\n",
        "tests/test_parser.py": "def test_parser(): pass\n"}, "baseline")
    spec = _make_project(bare)
    spec.config.update(compound={"enabled": True, "collect": True, "inject_author": True},
                       review={"pre_land": {"mode": "gated", "allow_pre_land_direct_done": True},
                               "post_land": {"auto_route_by_author": False, "default_reviewers": ["claude_opus_high"]}})
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    try:
        app.projects.register(spec)
        app.tasks.add_task("demo", TaskSpec("T", "Parse", owned_paths=("src/one.py",)))
        app.tasks.claim_task("demo", "T", owner_thread="author", harness="codex")
        bad = _push_branch_commit(work, base, "change", {"src/one.py": "value = -1\n"}, "bad")
        monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **_: {
            "verdict": "reject", "findings": [{"severity": "major", "detail": "negative", "location": "src/one.py:1"}]})
        assert land(app, bad).error == "pre_land_review_rejected"
        for _ in range(2):
            packet = app.dispatch("GET", "/v1/projects/demo/tasks/T/context", query={"view": "author"}).body["context"]
            assert packet["compound_lessons"][0]["check_ref"]
        fixed = _push_branch_commit(work, bad, "change", {"src/one.py": "value = 2\n"}, "fixed")
        monkeypatch.setattr(worker, "run_pre_land_candidate_review", lambda **_: {"verdict": "pass"})
        assert land(app, fixed).state == "succeeded"
        assert app.dispatch("POST", "/v1/projects/demo/compound/collect", raw_body=b"{}").status == 200
        roi = app.dispatch("GET", "/v1/projects/demo/compound/status").body["roi_summary"]
        assert roi["timing"]["late"] == 1 and roi["injected_done_30d"] == 0
        assert roi["prevention"]["intervention"]["families"] == 1
        assert roi["prevention"]["intervention"]["rejected_after"] == 0
        record("late", {"late_exposures": roi["timing"]["late"], "first_pass_attributable": False})
    finally:
        app.db.close()


def test_two_worktrees_wait_drift_and_stale_mail(clean):
    root = checkout(clean)
    db = clean / "state/db"

    def call(*argv, cwd=root, rc=0):
        return cli(cwd, "--db", db, *argv, rc=rc)

    call("init", "--no-verify")
    base = git(root, "rev-parse", "HEAD")

    def claim(name, declaration):
        task = call("task", "add", "--title", name, "--paths", name + ".py",
                    "--label", declaration, "--ac", "Exercise `tests/test_small.py`")["task"]
        receipt = call("task", "claim", "--id", task["task_id"], "--harness", "human",
                       "--owner", name, "--worktree", "--worktree-dir", clean / "wts")
        tree = Path(receipt["worktree_path"])
        (tree / (name + ".py")).write_text("version = 1\n")
        git(tree, "add", name + ".py")
        git(tree, "commit", "-m", name)
        return task["task_id"], tree, read_local_claim_state(tree)["claim_token"]

    provider, p, _ = claim("provider", "provides:report@v1")
    consumer, c, old = claim("consumer", "consumes:report@v1")
    assert p != c and git(p, "rev-parse", "HEAD^") == git(c, "rev-parse", "HEAD^") == base

    def preview():
        return call("project", "explain", "--task", consumer, "--base", base, "--json", cwd=c)

    def bump(version):
        return call("task", "update", "--id", provider, "--remove-label", f"provides:report@v{version - 1}",
                    "--add-label", f"provides:report@v{version}", "--reason", "change interface")

    assert preview()["interface_drift"]["status"] == "unchanged"
    bump(2)
    assert preview()["interface_drift"]["status"] == "changed"
    handoff = ["task", "update", "--id", consumer, "--wait-for", provider, "--claim-token", old,
               "--expected-spec-rev", "1", "--resume-step", "verify", "--resume-commit",
               git(c, "rev-parse", "HEAD"), "--notify-on-ready"]
    assert call(*handoff)["task"]["state"] == "pending"
    assert not call("task", "next", "--anchor", consumer)["tasks"]
    bump(3)
    (p / "provider.py").write_text("version = 3\n")
    git(p, "commit", "-am", "update contract")
    delivered = call("land", "--wait", cwd=p)
    assert delivered["task_completion"]["state"] == "done"
    assert delivered["interface_advisory"]["conflicts"][0]["risk"] == "version_mismatch"
    message, = call("msg", "inbox", "--task", consumer, "--raw")["messages"]
    read = ["msg", "read", "--id", message["message_id"], "--raw"]
    meta = call(*read)["message"]["metadata"]
    assert meta["status"] == "contract_changed" and meta["changed_contract_ids"] == [provider]
    new = call("task", "claim", "--id", consumer, "--harness", "human", "--owner", "successor", "--raw", cwd=c)
    fresh = new["task"]["claim_token"]
    assert fresh != old
    context = call("task", "context", "--id", consumer, "--bind", cwd=c)["context"]
    assert context["interface_contracts"]["peers"][0]["risk"] == "version_mismatch"
    assert preview()["interface_warnings"][0]["risk"] == "version_mismatch"
    for _ in range(2):
        assert call(*read, "--ack")["message"]["metadata"]["status"] == "stale"
    assert call(*handoff, rc=4)["http_status"] == 409
    assert call("task", "show", "--id", consumer, "--raw")["task"]["claim_token"] == fresh
    assert git(c, "rev-parse", "HEAD") == context["dependency_resume"]["commit_sha"]
    assert not (root / "consumer.py").exists()
    record("handoff", {"worktrees": 2, "drift_before_handoff": True, "notices": 1,
                       "stale_acknowledgments": 2, "old_claim_refused": True})
