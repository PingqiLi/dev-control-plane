"""Exercise actual Git inputs at submission, worker start and after concurrent target updates."""

import pytest

from dcp.core import TaskSpec
from dcp.server import WorkerPool, worker
from test_batch2_p1_reliability import request
from test_land_fencing import _git, _init_bare_and_work, _push_branch_commit
from test_path_scope_option_c import _land, _setup_app


def _claim(app, tid, *paths, labels=()):
    app.tasks.add_task("demo", TaskSpec(tid, tid, owned_paths=paths, labels=labels))
    return app.tasks.claim_task("demo", tid, owner_thread=tid, harness="human")


def _run(app, response):
    assert response.status == 202, response.body
    oid = response.body["operation"]["operation_id"]
    assert WorkerPool(app).run_once(project_id="demo", operation_id=oid, run_maintenance=False)
    return app.ops.get("demo", oid)


def _forbidden(*args, **kwargs):
    pytest.fail("a conflicting or unauthorized integration reached expensive checks")


@pytest.mark.parametrize("advance", ["before_submit", "during_ci"])
def test_document_edit_retargeted_to_code_requires_rebase(tmp_path, monkeypatch, advance):
    bare, work, initial = _init_bare_and_work(tmp_path)
    old, new = "docs/a.md", "src/main.py"
    original = "".join(f"v_{i}={i}\n" for i in range(50))
    base = _push_branch_commit(work, initial, "main", {old: original}, "seed")
    head = _push_branch_commit(work, base, "candidate", {old: original.replace("v_0=0", "v_0=1")}, "edit")
    _git(work, "checkout", "-b", "move", base)
    (work / "src").mkdir()
    _git(work, "mv", old, new)
    _git(work, "commit", "-m", "rename to production path")
    _git(work, "push", "origin", "move")
    moved = _git(work, "rev-parse", "HEAD")
    # Prove this is a clean Git merge. The path receiving the edit, not a
    # textual conflict, invalidates the candidate's original review route.
    tree = _git(bare, "merge-tree", "--write-tree", moved, head).splitlines()[0]
    assert _git(bare, "show", f"{tree}:{new}").startswith("v_0=1\n")
    app = _setup_app(tmp_path, bare, extra_cfg={"review": {
        "pre_land": {"mode": "gated", "exempt_labels": ["archive"]}}})
    author = _claim(app, "T", old, new, labels=("archive",))
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", _forbidden)
    if advance == "before_submit":
        _git(bare, "update-ref", "refs/heads/main", moved, base)
        monkeypatch.setattr(app.verifier, "run_for_project", _forbidden)
    else:
        verify = app.verifier.run_for_project

        def move_after_check(*args, **kwargs):
            result = verify(*args, **kwargs)
            _git(bare, "update-ref", "refs/heads/main", moved, base)
            return result
        monkeypatch.setattr(app.verifier, "run_for_project", move_after_check)
    op = _run(app, _land(app, author, head))
    assert op.state == "failed" and op.result["error_code"] == "requires_rebase", (op.error, op.result)
    assert _git(bare, "rev-parse", "main") == moved
    assert _git(bare, "show", f"main:{new}").startswith("v_0=0\n")
    assert app.tasks.get("demo", "T").claim_token == author.claim_token


@pytest.mark.parametrize("fields", [("task_id",), ("claim_token",), ("task_id", "claim_token")])
def test_deliver_cannot_silently_discard_task_identity(tmp_path, fields):
    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "candidate", {"init.txt": "another owner's file"}, "outside")
    app = _setup_app(tmp_path, bare)
    author = _claim(app, "T", "docs")
    holder = _claim(app, "peer", "init.txt")
    identity = {key: getattr(author, key) for key in fields}
    response = request(app, "POST", "deliver", {
        "aggregate_key": "task:T", "commit_sha": head, "changed_files": ["docs/ok.md"],
        "changed_files_verified": True, **identity,
    })
    assert response.status == 400 and "/land" in response.body["message"]
    assert not app.ops.list(project_id="demo")
    assert _git(bare, "rev-parse", "main") == base
    assert app.tasks.get("demo", "peer").claim_token == holder.claim_token


@pytest.mark.parametrize("case", ["peer_copy", "protected", "caller_fake_added"])
def test_unverified_queue_does_not_take_path_facts_from_the_caller(tmp_path, monkeypatch, case):
    bare, work, base = _init_bare_and_work(tmp_path)
    base = _push_branch_commit(work, base, "main", {
        "src/existing.py": "FULL = True\n", "private/rules.py": "policy = 'old'\n",
    }, "seed")
    files = {
        "peer_copy": {"src/split.py": (work / "init.txt").read_text()},
        "protected": {"private/rules.py": "policy = 'new'\n"},
        "caller_fake_added": {"src/existing.py": "FULL = False\n"},
    }[case]
    head = _push_branch_commit(work, base, "candidate", files, "unsafe edit")
    app = _setup_app(tmp_path, bare, extra_cfg={"protected_paths": ["private"]})
    author = _claim(app, "T", *(("src/core.py",) if case == "caller_fake_added" else ()))
    holder = _claim(app, "peer", "init.txt")
    monkeypatch.setattr(app, "_authoritative_changed_files", lambda *a, **kw: ((), False))
    monkeypatch.setattr(app.verifier, "run_for_project", _forbidden)
    result = _land(app, author, head, changed_files=["src/safe.py"], changed_files_verified=True,
                   added_files=list(files), delivery_sources=[], merge_preview={"tree_oid": "a" * 40})
    assert result.status == 202 and result.body["operation"]["payload"]["changed_files_verified"] is False
    op = _run(app, result)
    assert op.state in ("failed", "queued"), op.state
    if case != "peer_copy":
        assert op.state == "failed" and next(iter(files)) in op.error
    else:
        assert "peer" in (op.error or "") or "peer" in str(op.result)
    assert _git(bare, "rev-parse", "main") == base
    assert app.tasks.get("demo", "T").claim_token == author.claim_token
    assert app.tasks.get("demo", "peer").claim_token == holder.claim_token


def test_unverified_queue_recovers_real_selector_inputs_before_ci(tmp_path, monkeypatch):
    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "candidate", {"src/core.py": "v = 1"}, "real target")
    app = _setup_app(tmp_path, bare)
    author = _claim(app, "T", "src/core.py")
    monkeypatch.setattr(app, "_authoritative_changed_files", lambda *a, **kw: ((), False))
    checks = []
    verify = app.verifier.run_for_project
    def track(*args, **kwargs):
        checks.append(tuple(kwargs["changed_files"]))
        return verify(*args, **kwargs)
    monkeypatch.setattr(app.verifier, "run_for_project", track)
    op = _run(app, _land(app, author, head, changed_files=["docs/fake.md"], changed_files_verified=True))
    assert op.state == "succeeded", op.error
    assert checks == [("src/core.py",)]
    assert app.tasks.get("demo", "T").context["completion_summary"]["changed_files"] == ["src/core.py"]


def test_forged_file_attestation_cannot_select_a_documentation_exemption(tmp_path, monkeypatch):
    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "candidate", {"src/core.py": "v = 1"}, "edit")
    app = _setup_app(tmp_path, bare, extra_cfg={"review": {
        "pre_land": {"mode": "gated", "exempt_labels": ["archive"]}}})
    author = _claim(app, "T", "src/core.py", labels=("archive",))
    packets = []

    def reject(*, task_packet, **kwargs):
        packets.append(task_packet)
        return {"verdict": "reject", "findings": [{
            "severity": "blocker", "location": "src/core.py:1", "evidence_quote": "v = 1",
            "detail": "Missing production integration", "confidence": .99,
        }]}
    monkeypatch.setattr(worker, "run_pre_land_candidate_review", reject)
    monkeypatch.setattr(app.verifier, "run_for_project", _forbidden)
    result = _land(app, author, head, changed_files=["docs/readme.md"], changed_files_verified=True,
                   added_files=[], review_profile="exempt", skip_ci_attestation={"authorized": True},
                   merge_preview={"base_sha": base, "tree_oid": "a" * 40})
    op = _run(app, result)
    assert op.state == "failed" and op.error == "pre_land_review_rejected"
    packet, = packets
    assert packet["review_profile"] == "code_strict" and packet["changed_files"] == ["src/core.py"]
    assert packet["changed_files_verified"] is True
    assert _git(bare, "rev-parse", "main") == base
