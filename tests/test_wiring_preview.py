"""The same Python wiring policy sees a candidate, a projected tree, and the final merge."""
import json

import pytest

from dcp.cli import main
from dcp.core import TaskSpec
from test_candidate_checks import example, git
from test_land_fencing import _git, _init_bare_and_work, _push_branch_commit
from test_parallel_merge_preview import _all_runs, execute
from test_path_scope_option_c import _setup_app


def _configure(app, repo, *, enabled=True):
    spec = app.projects.get("demo").spec
    spec.config["verify"]["repo_path"] = str(repo)
    spec.config["review"] = {"post_land": {"wiring_guard": {
        "enabled": True, "enforce_on_merge": enabled, "forbid_empty_literal_kwargs": ["rows"]}}}
    app.projects.update_config(spec)


def test_candidate_reports_gap_then_caller_without_submitting(example, capsys):
    app, repo, args = example
    _configure(app, repo)
    src = repo / "src"
    src.mkdir()
    (src / "missing_caller.py").write_text("launch(rows=[])\n")
    (repo / "tests").mkdir()
    (repo / "tests/test_import.py").write_text("import missing_caller\n")
    git("add", ".")
    git("commit", "-qm", "unconnected")
    head = git("rev-parse", "HEAD")
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    check = result["land_checklist"]["wiring"]
    assert result["authoritative"] is False and check["status"] == "failed"
    assert check["head"] == head and check["base"] == result["base"]
    assert check["orphan_modules"][0]["file"] == "src/missing_caller.py"
    assert check["hollow_kwargs"][0]["kwarg"] == "rows"
    assert "missing_caller.py" in " ".join(result["land_checklist"]["summary"])
    # A dirty working copy cannot repair the committed candidate.
    (src / "missing_caller.py").write_text("launch(rows=rows)\n")
    (src / "main.py").write_text("import missing_caller\n")
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["land_checklist"]["wiring"] == check
    git("add", ".")
    git("commit", "-qm", "real entry")
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["land_checklist"]["wiring"]["status"] == "passed"
    assert not _all_runs(app)
    assert not (repo / "never").exists()


def test_unpublished_candidate_never_borrows_green_from_target(example):
    app, repo, _ = example
    _configure(app, repo)
    result = app.dispatch("GET", "/v1/projects/demo/tasks/T/context", query={
        "view": "candidate", "files": json.dumps(["src/new.py"]),
        "base_sha": git("rev-parse", "main"), "commit_sha": "f"*40})
    assert result.status == 200
    checklist = result.body["context"]["candidate_checklist"]
    assert checklist["wiring"]["status"] == "unavailable"
    assert "未检查" in " ".join(checklist["summary"])
    assert not _all_runs(app)


@pytest.mark.parametrize("caller,enabled", [(True, True), (False, True), (False, False)])
def test_pre_ci_checks_the_projected_tree_not_a_stale_branch(tmp_path, caller, enabled):
    bare, work, base = _init_bare_and_work(tmp_path)
    path = "src/feature_probe.py"
    # Only the advanced target can supply the production caller.
    head = _push_branch_commit(work, base, "candidate", {path: "RESULT = 42\n"}, "add module")
    code = "import feature_probe\n" if caller else "print('ok')\n"
    live = _push_branch_commit(work, base, "main", {"src/main.py": code}, "parallel change")
    app = _setup_app(tmp_path, bare)
    _configure(app, bare, enabled=enabled)
    app.tasks.add_task("demo", TaskSpec("T", "Wiring", owned_paths=(path,)))
    claim = app.tasks.claim_task("demo", "T", owner_thread="dev", harness="codex")
    result = execute(app, claim, head)
    if not caller and enabled:
        assert result.state == "failed" and result.result["error_code"] == "wiring_check_failed"
        assert result.result["wiring_guard"]["orphan_modules"][0]["file"] == path
        assert result.result["base_sha"] == live and result.result["commit_sha"] == head
        assert _git(bare, "rev-parse", "main") == live
        assert not _all_runs(app)
    else:
        assert result.state == "succeeded", result.error
        assert _all_runs(app)
        assert _git(bare, "show", "main:" + path) == "RESULT = 42"


def test_legacy_adapter_without_preview_remains_supported():
    from types import SimpleNamespace
    from dcp.plugins.protocol import preview_wiring

    for acceptance in (None, object()):
        assert preview_wiring(SimpleNamespace(acceptance=acceptance), object(),
                              base_sha="a"*40, head_sha="b"*40, changed_files=("src/new.py",)) is None
