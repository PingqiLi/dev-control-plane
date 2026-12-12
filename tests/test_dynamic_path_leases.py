"""Advisory worktree reports and explicit server-side task path policy."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from dcp.core import ConflictError, StaleClaimError, StateDB, TaskSpec, ValidationError
from dcp.core.db import PATH_OBSERVATIONS
from dcp.core.policy import resolve_path_mode
from dcp.core.tasks import TaskBoard, path_scope
from dcp.core.tasks.path_scope import path_capabilities
from dcp.server import WorkerPool
from test_land_fencing import _git, _init_bare_and_work, _push_branch_commit
from test_path_scope_option_c import _land, _setup_app
from test_shared_non_exclusive_paths_and_lean_context import add, claim, make_app


def adaptive(**kwargs):
    return {"tasks": {"path_mode": "adaptive", **kwargs}}


def observe(board, task, paths, added=(), **kwargs):
    return board.observe_paths("demo", task.task_id, claim_token=task.claim_token,
                               paths=paths, added_paths=added, **kwargs)


def current(board, tid="A", **kwargs):
    return board.path_observations("demo", tid, **kwargs)


def test_expansion_does_not_edit_task_or_claim_and_is_idempotent(tmp_path):
    app = make_app(tmp_path, adaptive())
    board = app.tasks
    add(board, "A", "src/main.py")
    author = claim(board, "A")
    files = [f"src/feature{i}.py" for i in range(10)]
    result = observe(board, author, ["./caller.py", *files, "caller.py"], files, expected_revision=0)
    assert result == {"revision": 1, "changed": True, "accepted": True, "paths": ["caller.py", *files],
                      "added_paths": files, "conflicts": []}
    repeated = observe(board, author, [*reversed(files), "caller.py"], files, expected_revision=0)
    assert repeated == {**result, "changed": False}
    assert board.get("demo", "A") == author
    assert [item["path_prefix"] for item in board.active_leases("demo")] == ["src/main.py"]
    with board.db.read() as conn:
        stored = current(board, conn=conn)
        assert stored == {"revision": 1, "paths": result["paths"], "added_paths": files}
    assert observe(board, author, [], expected_revision=1)["revision"] == 2
    assert current(board) == {"revision": 2, "paths": [], "added_paths": []}
    with pytest.raises(ConflictError, match="stale"):
        observe(board, author, files, files, expected_revision=1)
    assert not current(board)["paths"]


def test_two_advisory_reports_and_one_hard_claim(tmp_path):
    board = make_app(tmp_path, adaptive()).tasks
    for task in ("A", "B"):
        add(board, task)
    a, b = claim(board, "A"), claim(board, "B")
    files = ["src/existing.py", "src/new.py"]
    observe(board, a, files, [files[1]])
    peer = observe(board, b, files, [files[1]])
    assert peer["accepted"] and {c["reason"] for c in peer["conflicts"]} == {"same_new_file", "concurrent_edit"}
    assert all(c["holder_task_id"] == "A" for c in peer["conflicts"])
    add(board, "C", "src")
    c = claim(board, "C")
    prior = current(board)
    blocked = observe(board, a, ["free.py", "src/new.py"], ["src/new.py"])
    assert not blocked["accepted"] and not blocked["changed"]
    assert [(c["path"], c["holder_task_id"]) for c in blocked["conflicts"]] == [("src/new.py", "C")]
    assert blocked["conflicts"][0]["held_path"] == "src"
    assert current(board) == prior and board.get("demo", "C") == c
    assert observe(board, a, ["src2/new.py"])["accepted"]
    with pytest.raises(ConflictError, match="held by task C"):
        board.validate_delivery_paths("demo", "A", files, added_paths=[files[1]])


@pytest.mark.parametrize("path", [
    "tests/conftest.py", "src/pkg/__init__.py", ".github/workflows/main.yml", ".gitlab-ci.yml",
    "Jenkinsfile", "pyproject.toml", "db/migrations/1.py", "src/private/key", "docs/catalog.json",
    "data/frozen/1", "infra/serialized/job",
])
def test_implicit_scope_never_crosses_sensitive_inputs(tmp_path, monkeypatch, path):
    monkeypatch.setattr(path_scope, "ADAPTIVE_DELIVERY_ENABLED", True)
    config = {**adaptive(shared_non_exclusive_paths=["tests"]), "protected_paths": ["src/private"],
              "merge": {"migration_prefixes": ["db/migrations"], "frozen_migration_prefixes": ["data/frozen"],
                        "serialized_path_prefixes": "infra/serialized"},
              "goal_catalog": {"repo_relpath": "docs/catalog.json"}}
    board = make_app(tmp_path, config).tasks
    add(board, "A", "src/pkg/core.py")
    author = claim(board, "A")
    prior = observe(board, author, ["ok.py"])
    result = observe(board, author, ["free", path], [path])
    assert result["conflicts"][0]["reason"] == "explicit_scope_required"
    assert not result["accepted"] and current(board)["paths"] == prior["paths"]
    for added in ((), (path,)):
        with pytest.raises(ConflictError, match="update the task scope"):
            board.validate_delivery_paths("demo", "A", [path], added_paths=added)
    updated, diff, audit = board.update_task("demo", "A", owned_paths=[path], reason="needed entry point")
    assert "owned_paths" in diff and audit and updated.context["spec_rev"] == author.context["spec_rev"] + 1
    assert not current(board)["paths"]
    assert [lease["path_prefix"] for lease in board.active_leases("demo")] == [path]
    assert not board.validate_delivery_paths("demo", "A", [path], added_paths=[path])


@pytest.mark.parametrize("policy", [
    {"path_mode": "none"}, {"path_mode": 1}, {"path_mode": []}, {"path_mode": None},
    {"adaptive_paths": [".."]}, {"adaptive_paths": ["src/**"]}, {"adaptive_paths": "/abs"},
    {"allow_new_test_files": "false"}, {"allow_new_sibling_splits": 1},
])
def test_bad_policy_fails_registration(tmp_path, policy):
    with pytest.raises(ValidationError):
        make_app(tmp_path, {"tasks": policy})


@pytest.mark.parametrize("paths,added,options", [
    (None, (), {}), ("src/a", (), {}), (["."], (), {}), (["src/"], (), {}), (["../a"], (), {}),
    ([".git/config"], (), {}), (["-a"], (), {}), (["src\\a.py"], (), {}), (["/tmp/a"], (), {}),
    (["safe"], ["missing"], {}), (["a"] * 257, (), {}), (["a" * 400 + str(n) for n in range(90)], (), {}),
    ([], (), {"complete": False}), ([], (), {"expected_revision": True}), ([], (), {"expected_owner_gen": -1}),
])
def test_invalid_or_truncated_report_is_not_a_withdrawal(tmp_path, paths, added, options):
    board = make_app(tmp_path, adaptive()).tasks
    add(board, "A", "lib")
    task = claim(board, "A")
    observe(board, task, ["a"])
    with pytest.raises(ValidationError):
        observe(board, task, paths, added, **options)
    assert current(board)["paths"] == ["a"]


def test_claim_lifetimes_restart_release_rekey_and_cancel(tmp_path):
    board = make_app(tmp_path, adaptive()).tasks
    add(board, "A", "src")
    a = claim(board, "A")
    observe(board, a, ["src/helper.py", "other.py"])
    reopened = TaskBoard(StateDB(tmp_path / "state.sqlite3"))
    assert current(reopened)["paths"] == ["other.py", "src/helper.py"]
    board.release_task_paths("demo", "A", claim_token=a.claim_token, paths=["src"])
    assert current(reopened) == {"revision": 2, "paths": [], "added_paths": []}
    observe(board, a, ["other.py"], expected_revision=2)
    board.escalate_task("demo", "A", reason="check", preserve_claim=True)
    assert current(board)["paths"] == ["other.py"]
    with pytest.raises(StaleClaimError):
        observe(board, a, [])
    board.submit_decision("demo", "A", action="keep_current_plan")
    board.requeue_task("demo", "A", expected_claim_token=a.claim_token)
    assert not current(board)["paths"]
    again = claim(board, "A")
    observe(board, again, ["reclaimed"])
    with pytest.raises(StaleClaimError):
        observe(board, a, [])
    with pytest.raises(StaleClaimError):
        observe(board, again, [], expected_owner_gen=a.context["owner_gen"])
    assert current(board)["paths"] == ["reclaimed"]
    board.rekey_local_task("demo", "A", "A-rekey", reason="rename during work")
    assert not current(board, "A-rekey")["paths"]
    after = board.get("demo", "A-rekey")
    observe(board, after, ["renamed"])
    board.cancel_task("demo", "A-rekey", expected_claim_token=after.claim_token)
    assert not current(board, "A-rekey")["paths"]
    with board.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM kv_state WHERE namespace=?", (PATH_OBSERVATIONS,)).fetchone()


def test_expiration_does_not_require_reaper_and_cannot_be_revived_by_stale_identity(tmp_path):
    board = make_app(tmp_path, adaptive()).tasks
    add(board, "A")
    task = board.claim_task("demo", "A", owner_thread="author", harness="human", now=10, lease_seconds=10)
    observe(board, task, ["new-file"], now=19)
    assert not current(board, now=20)["paths"]
    with pytest.raises(StaleClaimError):
        observe(board, task, ["changed"], now=20)
    with pytest.raises(StaleClaimError):
        board.heartbeat_task("demo", "A", claim_token=task.claim_token, now=20)
    assert board.expire_task_leases(project_id="demo", now=21)
    replacement = claim(board, "A")
    assert not current(board)["paths"]
    with pytest.raises(StaleClaimError):
        board.heartbeat_task("demo", "A", claim_token=task.claim_token)
    assert board.get("demo", "A") == replacement


def test_mode_switch_invalidates_snapshots_and_never_turns_hints_into_access(tmp_path, monkeypatch):
    monkeypatch.setattr(path_scope, "ADAPTIVE_DELIVERY_ENABLED", False)
    app = make_app(tmp_path, adaptive())
    board = app.tasks
    add(board, "A", "src/a")
    task = claim(board, "A")
    assert resolve_path_mode({}) == "legacy"
    assert path_capabilities(adaptive()) == {"mode": "adaptive", "observations": True, "automatic_delivery": False}
    observe(board, task, ["caller.py"])
    with pytest.raises(ConflictError):
        board.validate_delivery_paths("demo", "A", ["caller.py"])
    monkeypatch.setattr(path_scope, "ADAPTIVE_DELIVERY_ENABLED", True)
    assert board.validate_delivery_paths("demo", "A", ["caller.py"]) == {"exclusive_paths": ["caller.py"]}
    spec = app.projects.get("demo").spec
    for mode in ("strict", "read_only", "legacy"):
        app.projects.update_config(replace(spec, config={"tasks": {"path_mode": mode}}))
        assert not current(board)["paths"]
        with pytest.raises(ConflictError):
            observe(board, task, [])
        with pytest.raises(ConflictError):
            board.validate_delivery_paths("demo", "A", ["caller.py"])
    app.projects.update_config(spec)
    assert not current(board)["paths"]
    assert board.get("demo", "A") == task


@pytest.mark.parametrize("mode,owned,allowed", [
    ("strict", (), False), ("strict", ("src/a.py",), False), ("strict", (".",), True),
    ("read_only", (".",), False), ("legacy", (), True), ("adaptive", (), True),
])
def test_task_modes_have_distinct_write_permissions(tmp_path, monkeypatch, mode, owned, allowed):
    monkeypatch.setattr(path_scope, "ADAPTIVE_DELIVERY_ENABLED", True)
    board = make_app(tmp_path, {"tasks": {"path_mode": mode}}).tasks
    add(board, "A", *owned)
    task = claim(board, "A")
    if allowed:
        result = board.validate_delivery_paths("demo", task.task_id, ["src/new.py"], added_paths=["src/new.py"])
        assert result == ({} if owned else {"exclusive_paths": ["src/new.py"]})
    else:
        with pytest.raises(ConflictError):
            board.validate_delivery_paths("demo", task.task_id, ["src/new.py"], added_paths=["src/new.py"])


def test_adaptive_prefixes_and_disabled_exceptions(tmp_path, monkeypatch):
    monkeypatch.setattr(path_scope, "ADAPTIVE_DELIVERY_ENABLED", True)
    board = make_app(tmp_path, adaptive(adaptive_paths=["src", "tests"], allow_new_test_files=False,
                                        allow_new_sibling_splits=False)).tasks
    add(board, "A", "src/a.py")
    claim(board, "A")
    for path in ("src/b.py", "tests/test_a.py", "src2/caller.py"):
        with pytest.raises(ConflictError):
            board.validate_delivery_paths("demo", "A", [path], added_paths=[path])
    assert board.validate_delivery_paths("demo", "A", ["src/existing.py"]) == {"exclusive_paths": ["src/existing.py"]}
    with pytest.raises(ConflictError):
        board.validate_delivery_paths("demo", "A", ["src2/existing.py"])


def test_competing_same_revision_only_one_change_commits(tmp_path):
    board = make_app(tmp_path, adaptive()).tasks
    add(board, "A")
    task = claim(board, "A")
    def publish(path):
        try:
            return observe(board, task, [path], expected_revision=0)["changed"]
        except ConflictError:
            return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(publish, ["first", "second"])) == [False, True]
    assert current(board)["revision"] == 1


def test_large_snapshot_staged_and_replaced_without_changing_active_locks(tmp_path):
    board = make_app(tmp_path, adaptive()).tasks
    add(board, "A", "src")
    task = claim(board, "A")
    files = ["a_long_filename_that_is_not_an_early_lock_%04d.py" % i for i in range(120)]
    for i in (0, 1):
        assert observe(board, task, files[i:])["revision"] == i + 1
    with board.db.read() as conn:
        rows = conn.execute("SELECT * FROM kv_state WHERE namespace=?", (PATH_OBSERVATIONS,)).fetchall()
        assert len(rows) == 1 and rows[0]["value_cas_sha256"] and not rows[0]["value_inline"]
    assert current(board)["paths"] == files[1:]
    assert board.get("demo", "A") == task


@pytest.mark.parametrize("reported", [True, False])
def test_land_uses_verified_files_and_clears_observations(tmp_path, monkeypatch, reported):
    monkeypatch.setattr(path_scope, "ADAPTIVE_DELIVERY_ENABLED", True)
    bare, work, base = _init_bare_and_work(tmp_path)
    head = _push_branch_commit(work, base, "candidate", {"new/module.py": "value = 1", "init.txt": "update",
                                                        "tests/test_new.py": "def test_ok(): pass"}, "expansion")
    app = _setup_app(tmp_path, bare, extra_cfg=adaptive())
    app.tasks.add_task("demo", TaskSpec("A", "deliver", owned_paths=("src/a.py",)))
    author = claim(app.tasks, "A")
    # The client reports an unrelated file. Only the actual Git tree is authoritative.
    if reported:
        observe(app.tasks, author, ["diagnostic-only.py"])
    response = _land(app, author, head, skip_ci_reason="local checks")
    assert response.status == 202, response.body
    assert WorkerPool(app).run_once(run_maintenance=False)
    op = app.ops.get("demo", response.body["operation"]["operation_id"])
    assert op.state == "succeeded", op.error
    assert _git(bare, "show", "main:new/module.py") == "value = 1"
    assert not current(app.tasks)["paths"] and not app.tasks.active_leases("demo")


def test_shared_file_change_can_cooperate_but_same_new_name_cannot_be_appropriated(tmp_path, monkeypatch):
    monkeypatch.setattr(path_scope, "ADAPTIVE_DELIVERY_ENABLED", True)
    board = make_app(tmp_path, adaptive(shared_non_exclusive_paths=["docs"])).tasks
    add(board, "A", "src/a.py")
    add(board, "B", "docs/existing", "docs/new")
    a, b = claim(board, "A"), claim(board, "B")
    assert observe(board, a, ["docs/existing"])["accepted"]
    assert board.validate_delivery_paths("demo", "A", ["docs/existing"]) == {"shared_paths": ["docs/existing"]}
    response = observe(board, a, ["docs/new"], ["docs/new"])
    assert not response["accepted"] and response["conflicts"][0]["holder_task_id"] == b.task_id
    with pytest.raises(ConflictError, match="held by task B"):
        board.validate_delivery_paths("demo", "A", ["docs/new"], added_paths=["docs/new"])


def test_issue_import_and_fence_respect_observation_boundaries(tmp_path, monkeypatch):
    monkeypatch.setattr(path_scope, "ADAPTIVE_DELIVERY_ENABLED", True)
    board = make_app(tmp_path, adaptive()).tasks
    add(board, "A", "src")
    a = claim(board, "A")
    observe(board, a, ["a.py"])
    fence = board.acquire_delivery_fence("demo", "A", operation_id="op", commit_sha="a" * 40,
                                         claim_token=a.claim_token, changed_paths=("other",))
    assert fence.context["delivery_fence"]["exclusive_paths"] == ["other"]
    with pytest.raises(ConflictError, match="during delivery"):
        observe(board, a, [])
    board.release_delivery_fence("demo", "A", operation_id="op")
    assert current(board)["paths"] == ["a.py"]
    result, _ = board.upsert_external_task("demo", TaskSpec("A", "A", owned_paths=("other",)))
    assert result.owned_paths == ("other",) and not current(board)["paths"]
