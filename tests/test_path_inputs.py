"""Sources stay separate through a claim, a release, a new candidate and a real delivery."""
from dataclasses import replace
import json

import pytest

from dcp.core import TaskSpec, ValidationError
from dcp.core.tasks.path_inputs import candidate_paths, delivered_paths, planned_paths, reserved_paths
from dcp.pipeline.path_evidence import git_delivery_paths, opening_paths
from test_author_verification_plan import make_app
from test_land_fencing import _git, _init_bare_and_work, _push_branch_commit

BASE = "a" * 40
HEAD = "b" * 40


def _preview(app, files, commit=HEAD):
    response = app.dispatch("GET", "/v1/projects/demo/tasks/T/context", query={
        "view": "candidate", "files": json.dumps(files), "base_sha": BASE, "commit_sha": commit,
    })
    assert response.status == 200, response.body
    return response.body["context"]


def test_only_an_explicit_edit_changes_the_plan(tmp_path):
    app = make_app(tmp_path)
    board = app.tasks
    board.add_task("demo", TaskSpec("T", "Feature", owned_paths=("./src/", "src"),
                                    acceptance=("Exercise `bin/run`",)))
    task = board.claim_task("demo", "T", owner_thread="first", harness="codex")
    assert planned_paths(task).paths == reserved_paths(task).paths == ("src",)
    first = _preview(app, ["./bin/run", "bin/run"])
    assert first["candidate_checklist"]["commands"][0]["name"] == "entry"
    assert first["land_checklist"]["commands"][0]["name"] == "unit"
    assert _preview(app, [])["candidate_checklist"]["path_evidence"]["status"] == "complete"
    assert app.dispatch("GET", "/v1/projects/demo/tasks/T/context", query={"view": "candidate"}).status == 400
    assert board.get("demo", "T") == task
    receipt, _ = board.release_task_paths("demo", "T", paths=["src/"], claim_token=task.claim_token)
    assert receipt.owned_paths == ()  # old receipt shape
    assert planned_paths(receipt.to_dict()).paths == planned_paths(receipt).paths == ("src",)
    assert not reserved_paths(receipt).paths
    board.requeue_task("demo", "T", expected_claim_token=task.claim_token)
    second = board.claim_task("demo", "T", owner_thread="second", harness="codex")
    assert reserved_paths(second).paths == second.planned_paths == ("src",)
    assert second.claim_token != task.claim_token
    context = _preview(app, ["src/other.py"], "c" * 40)
    preview = context["candidate_checklist"]
    assert [c["name"] for c in preview["commands"]] == ["unit"]
    assert not preview["verification_plan"]["criteria"][0]["referenced_paths"]
    assert preview["path_evidence"]["commit_sha"] == "c" * 40
    assert not preview["path_evidence"]["verified"]
    assert board.get("demo", "T") == second
    revision = planned_paths(receipt).spec_rev
    assert context["spec_rev"] == revision and not context["spec_changed"]
    updated, diff, _ = board.update_task("demo", "T", owned_paths=["bin/run"], reason="Correct plan")
    assert diff["owned_paths"] == {"before": ["src"], "after": ["bin/run"]}
    assert updated.context["edit_history"][-1]["reason"] == "Correct plan"
    assert planned_paths(updated).spec_rev == revision + 1
    assert board.build_task_context("demo", "T")["spec_changed"]
    board.ack_task_spec("demo", "T", claim_token=second.claim_token, expected_rev=revision + 1)
    assert not board.build_task_context("demo", "T")["spec_changed"]


def test_missing_empty_stale_and_incomplete_are_distinct():
    assert planned_paths({"owned_paths": []}).complete
    assert planned_paths({}).status == "missing"
    assert planned_paths({"paths": ["./a/", "a"]}).paths == ("a",)
    assert reserved_paths({"owned_paths": ["src"]}).status == "missing"
    assert reserved_paths({"reserved_paths": ["a"], "claim_lease_until": 100}, now=100).status == "stale"
    assert candidate_paths(None).status == "missing"
    empty = candidate_paths([])
    assert empty.paths == () and empty.complete and not empty.verified
    refs = {"base_sha": BASE, "commit_sha": HEAD}
    assert candidate_paths([], **refs, verified=True).verified
    assert not candidate_paths(["a"], verified=True).verified
    stale = candidate_paths(["a"], **refs, verified=True, expected_commit=BASE)
    assert stale.status == "stale" and not stale.paths and not stale.verified
    assert candidate_paths([], **refs, expected_base=HEAD).status == "stale"
    assert candidate_paths(["a"], **refs, verified=True, complete=False).status == "partial"
    for files in (".", ["."], ["../outside"], ["/root"], ["-option"], [1]):
        with pytest.raises(ValidationError):
            candidate_paths(files)


def test_a_delivery_never_borrows_the_candidate_or_plan():
    summary = {"commit_sha": HEAD, "base_sha": BASE}
    packet = {"context": {"completion_summary": summary}, "owned_paths": ["src"],
              "changed_files": ["candidate"], "reserved_paths": ["other"]}
    assert delivered_paths(packet).status == "missing"
    summary["changed_files"] = ["file"]
    assert delivered_paths(packet).paths == ("file",)
    assert not delivered_paths(packet, trusted=True).verified  # no producer completeness flag
    for size in (64, 65):
        summary["changed_files"] = [f"file-{i}" for i in range(size)]
        assert delivered_paths(packet).status == "partial"
    summary["changed_files_complete"] = False
    assert not delivered_paths(packet, trusted=True).verified
    summary["changed_files_complete"] = True
    assert not delivered_paths(packet).verified  # a manual completion can contain arbitrary metadata
    verified = delivered_paths(packet, expected_commit=HEAD, trusted=True)
    assert verified.complete and verified.verified and verified.base_sha == BASE
    assert verified.as_dict()["paths"] == summary["changed_files"]
    assert delivered_paths(packet, expected_commit=BASE).status == "stale"
    summary["changed_files"] = []
    assert delivered_paths({"completion_summary": summary}).complete
    for bad in ("src/a.py", ["../outside"], [None]):
        summary["changed_files"] = bad
        assert delivered_paths(packet, trusted=True).status == "partial"
    summary["commit_sha"] = "not-a-sha"
    assert not delivered_paths(packet, trusted=True).verified


def test_reconstruct_truncated_receipt_across_multiple_commits(tmp_path):
    bare, work, old = _init_bare_and_work(tmp_path)
    files = {f"src/{i}.py": f"value = {i}\n" for i in range(70)}
    middle = _push_branch_commit(work, old, "main", files, "first change")
    head = _push_branch_commit(work, middle, "main", {"late.py": "import sys\n"}, "second change")
    evidence = git_delivery_paths(bare, base_sha=old, commit_sha=head)
    assert evidence.verified and evidence.complete
    assert set(evidence.paths) == {*files, "late.py"}
    assert git_delivery_paths(bare, base_sha=old, commit_sha=old).paths == ()
    with pytest.raises(ValidationError):
        git_delivery_paths(bare, base_sha=BASE, commit_sha=head)


def test_opening_accepts_only_confirmed_hard_references_in_target_tree(tmp_path):
    bare, work, seed = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, seed, "main", {
        "src/real.py": "OK\n", "bin/run": "run\n", "src/explore.py": "Explore",
        "only.py": "old", "src/command.py": "cmd", "outside": "root",
    }, "entry points")
    _git(work, "checkout", "-b", "candidate")
    (work / "src" / "link.py").symlink_to("real.py")
    (work / "src" / "local.py").write_text("unmerged")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "local-only")
    local = _git(work, "rev-parse", "HEAD")
    app = make_app(tmp_path)
    spec = app.projects.get("demo").spec
    spec.config["verify"]["commands"].append({"name": "src/command.py", "cmd": ["true"]})
    task = app.tasks.add_task("demo", TaskSpec(
        "T", "Do not guess from src/explore.py",
        owned_paths=("./src/", "future.py"),
        acceptance=("Use `./src//real.py` and `bin/run` in `src/`", "Check `only.py`",
                    "`src/link.py`, `src/local.py`, `src/command.py`, `src/no.py`, `outside`, `./../outside`",
                    "`/bin/run` `pytest src/explore.py` `src/*.py` `src/../only.py` `cat $(touch bad)`"),
        exploratory_acceptance=("Explore `src/explore.py`",)))
    before = task.to_dict()
    plan = opening_paths(spec, task, repo_dir=work)
    assert plan == opening_paths(spec, task, repo_dir=bare)
    assert plan.base_sha == head and not plan.verified and plan.source == "opening"
    assert plan.entrypoints == ("src/real.py", "bin/run", "only.py")
    assert plan.paths == (*plan.entrypoints, "future.py")
    assert opening_paths(spec, task, repo_dir=work, base_sha=seed).paths == task.planned_paths
    source = opening_paths(spec, task, repo_dir=work, base_sha=local)
    assert "src/local.py" in source.entrypoints and "src/link.py" not in source.entrypoints
    assert opening_paths(spec, task, repo_dir=work, base_sha=BASE).status == "partial"
    assert task.to_dict() == before and not (work / "bad").exists()
    with pytest.raises(ValidationError):
        opening_paths(spec, task, repo_dir=work, base_sha="--help")


def test_opening_bounds_literal_lookup_and_handles_missing_repository(tmp_path):
    bare, work, seed = _init_bare_and_work(tmp_path)
    files = {f"src/{i}.py": f"value = {i}\n" for i in range(70)}
    _push_branch_commit(work, seed, "main", files, "many files")
    app = make_app(tmp_path)
    spec = app.projects.get("demo").spec
    task = app.tasks.add_task("demo", TaskSpec("T", "Task", acceptance=tuple(f"`{p}`" for p in files)))
    partial = opening_paths(spec, task, repo_dir=bare)
    assert not partial.complete and len(partial.paths) == 64
    assert not opening_paths(spec, task).paths
    no_hints = replace(task, acceptance=("No literal references",))
    assert opening_paths(spec, no_hints).complete and not opening_paths(spec, no_hints).paths
