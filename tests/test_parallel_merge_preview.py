"""End-to-end checks on the combined tree, with no mutable author checkout."""
import json
import sys

import pytest

from dcp.core import TaskSpec
from dcp.pipeline.verification_summary import unpack_summary
from dcp.server import WorkerPool, worker
from test_land_fencing import _git, _init_bare_and_work, _push_branch_commit
from test_path_scope_option_c import _setup_app, _land


def _run_summary(app, run_id):
    with app.db.read() as conn:
        row = conn.execute(
            "SELECT summary_json FROM verification_runs WHERE project_id = 'demo' AND run_id = ?",
            (run_id,),
        ).fetchone()
    assert row is not None, f"missing verification run {run_id}"
    return unpack_summary(row["summary_json"], app.db.cas)


def _all_runs(app):
    with app.db.read() as conn:
        rows = conn.execute(
            "SELECT run_id, commit_sha, status, summary_json FROM verification_runs "
            "WHERE project_id = 'demo' ORDER BY created_at, run_id"
        ).fetchall()
    return [
        (r["run_id"], r["commit_sha"], r["status"], unpack_summary(r["summary_json"], app.db.cas))
        for r in rows
    ]


def candidate(tmp_path, *, strategy="squash", check="print('ok')", conflict=False, extra=None):
    bare, work, base = _init_bare_and_work(tmp_path)
    original = "left = 0\n" + "# padding\n" * 15 + "right = 0\n"
    base = _push_branch_commit(work, base, "main", {"app.py": original}, "seed")
    head = _push_branch_commit(work, base, "topic", {"app.py": original.replace("left = 0", "left = 1")}, "left")
    updated = original.replace("left = 0", "left = 2") if conflict else original.replace("right = 0", "right = 1")
    live = _push_branch_commit(work, base, "main", {"app.py": updated}, "right")
    cfg = {"verify": {"executor": "local_sandbox", "repo_path": str(bare), "commands": [
        {"name": "check", "cmd": ["python3", "-c", check]}]},
        "merge": {"strategy": strategy, "target_branch": "main", "local_only": True}, **(extra or {})}
    app = _setup_app(tmp_path, bare, extra_cfg=cfg)
    app.tasks.add_task("demo", TaskSpec("T", "Modify app", owned_paths=("app.py",)))
    claim = app.tasks.claim_task("demo", "T", owner_thread="dev", harness="codex")
    return app, bare, work, claim, head, live


def execute(app, claim, head, **kw):
    receipt = _land(app, claim, head, **kw)
    assert receipt.status == 202, receipt.body
    assert WorkerPool(app).run_once(run_maintenance=False)
    return app.ops.get("demo", receipt.body["operation"]["operation_id"])


@pytest.mark.parametrize("strategy", ["merge", "squash"])
@pytest.mark.parametrize("valid", [True, False])
def test_check_combined_tree_even_if_each_branch_was_green(tmp_path, strategy, valid):
    cmd = "from app import left, right; assert left+right <= " + ("2" if valid else "1")
    app, bare, work, claim, head, live = candidate(tmp_path, strategy=strategy, check=cmd)
    op = execute(app, claim, head)
    proof = op.result["merge_preview"]
    assert proof["base_sha"] == live and proof["commit_sha"] == head
    assert proof["basis"] == "integration_tree" and proof["verification_mode"] == "targeted"
    assert proof["verified_commit"] != head and proof["verification_status"] == ("passed" if valid else "failed")
    assert _run_summary(app, proof["run_id"])["mode"] == "targeted"
    assert proof["tree_oid"] == _git(bare, "rev-parse", proof["verified_commit"] + "^{tree}")
    assert _git(work, "rev-parse", "HEAD") == live
    if valid:
        assert op.state == "succeeded"
        assert proof["tree_oid"] == _git(bare, "rev-parse", "main^{tree}")
        summary = app.tasks.get("demo", "T").context["completion_summary"]
        assert summary["base_sha"] == live and summary["path_operation_id"] == op.operation_id
    else:
        assert op.state == "failed" and op.result["error_code"] == "integration_check_failed"
        assert _git(bare, "rev-parse", "main") == live


@pytest.mark.parametrize("executor", ["local", "remote_pull"])
@pytest.mark.parametrize("added", [True, False])
def test_conflict_precedes_review_and_ci(tmp_path, monkeypatch, executor, added):
    app, bare, work, claim, head, live = candidate(
        tmp_path, conflict=True, extra={"review": {"pre_land": {"mode": "gated", "executor": executor}}})
    if added:
        original = _git(bare, "rev-parse", live + "^")
        head = _push_branch_commit(work, original, "topic2", {"nested/new.txt": "two"}, "new")
        live = _push_branch_commit(work, live, "main", {"nested/new.txt": "one"}, "other")
        app.tasks.update_task("demo", "T", owned_paths=["nested/new.txt"])
        app.tasks.ack_task_spec("demo", "T", claim_token=claim.claim_token, expected_rev=2)
    def forbidden(*a, **kw):
        pytest.fail("expensive operation started")
    monkeypatch.setattr(worker, "_pre_land_review", forbidden)
    monkeypatch.setattr(app.verifier, "run_for_project", forbidden)
    op = execute(app, claim, head)
    assert op.state == "failed" and op.result["error_code"] == "merge_conflict"
    assert op.result["conflict_paths"] == (["nested/new.txt"] if added else ["app.py"])
    assert op.result["base_sha"] == live and op.result["commit_sha"] == head
    assert app.tasks.get("demo", "T").claim_token == claim.claim_token
    assert _git(bare, "rev-parse", "main") == live


def test_fast_forward_only_cannot_use_a_merge_tree(tmp_path):
    app, bare, _, claim, head, live = candidate(tmp_path, strategy="ff-only")
    op = execute(app, claim, head)
    assert op.state == "failed" and op.result["error_code"] == "requires_rebase"
    assert _git(bare, "rev-parse", "main") == live


@pytest.mark.parametrize("pinned", [False, True])
def test_drift_during_integration_is_bounded(tmp_path, monkeypatch, pinned):
    app, bare, work, claim, head, live = candidate(tmp_path)
    calls = []
    verify = app.verifier.execute_spec

    def race(spec, plan, **kwargs):
        result = verify(spec, plan, **kwargs)
        if plan.commit_sha != head:
            current = _git(bare, "rev-parse", "main")
            calls.append(_push_branch_commit(work, current, "main", {"serial": str(len(calls))}, "advance"))
        return result
    monkeypatch.setattr(app.verifier, "execute_spec", race)
    op = execute(app, claim, head, **({"expected_base_sha": live} if pinned else {}))
    assert op.state == "failed" and op.result["base_branch_moved"]
    assert len(calls) == (1 if pinned else 3) and _git(bare, "rev-parse", "main") == calls[-1]


def test_new_sibling_requires_real_signoff_before_completion(tmp_path):
    app, bare, work, claim, _, live = candidate(
        tmp_path, extra={"review": {"signoff": {"human_signoff_paths": ["tests/new.py"]}}})
    head = _push_branch_commit(work, live, "new-tests", {"tests/new.py": "print(42)"}, "test")
    op = execute(app, claim, head)
    assert op.state == "succeeded"
    assert app.tasks.get("demo", "T").state == "awaiting_acceptance"


def test_policy_change_during_check_never_publishes_a_stale_pass(tmp_path, monkeypatch):
    app, bare, work, claim, head, live = candidate(tmp_path)
    verify = app.verifier.execute_spec

    def change(spec, plan, **kw):
        result = verify(spec, plan, **kw)
        if plan.commit_sha != head:
            new = app.projects.get("demo").spec
            new.config["verify"]["commands"][0]["cmd"] = ["false"]
            app.projects.update_config(new)
        return result

    monkeypatch.setattr(app.verifier, "execute_spec", change)
    op = execute(app, claim, head)
    assert op.state == "failed" and op.result["error_code"] == "project_policy_changed"
    assert _git(bare, "rev-parse", "main") == live


def test_review_packet_carries_verified_files(tmp_path, monkeypatch):
    app, _, _, claim, head, _ = candidate(tmp_path, extra={"review": {"pre_land": {"mode": "gated"}}})
    packets = []

    def review(task_packet, **kw):
        packets.append(task_packet)
        return {"verdict": "pass"}

    monkeypatch.setattr(worker, "run_pre_land_candidate_review", review)
    op = execute(app, claim, head)
    assert op.state == "succeeded", op.error
    assert packets[0]["changed_files_verified"] is True and packets[0]["changed_files"] == ["app.py"]
    assert packets[0]["commit_sha"] == head
    assert packets[0]["authoritative_base_sha"] == op.result["merge_preview"]["base_sha"]


def test_candidate_tree_unchanged_skips_integration_rerun(tmp_path):
    bare, work, base = _init_bare_and_work(tmp_path)
    base = _push_branch_commit(work, base, "main", {"app.py": "value = 1\n"}, "seed")
    head = _push_branch_commit(work, base, "topic", {"app.py": "value = 2\n"}, "edit")
    cfg = {
        "verify": {
            "executor": "local_sandbox",
            "repo_path": str(bare),
            "commands": [{"name": "check", "cmd": [sys.executable, "-c", "import app; assert app.value == 2"]}],
        },
        "merge": {"strategy": "squash", "target_branch": "main", "local_only": True},
    }
    app = _setup_app(tmp_path, bare, extra_cfg=cfg)
    app.tasks.add_task("demo", TaskSpec("T", "Modify app", owned_paths=("app.py",)))
    claim = app.tasks.claim_task("demo", "T", owner_thread="dev", harness="codex")
    op = execute(app, claim, head)
    assert op.state == "succeeded", op.error
    proof = op.result["merge_preview"]
    assert proof["basis"] == "candidate_tree"
    assert "verified_commit" not in proof and "run_id" not in proof
    runs = _all_runs(app)
    assert len(runs) == 1 and runs[0][1] == head and runs[0][3]["mode"] == "targeted"


def _monorepo_fixture(tmp_path, *, beta_limit_on_main=6, beta_fails=True, integ_fails=True, extra_gov_fails=True):
    bare, work, base = _init_bare_and_work(tmp_path)
    seed_files = {
        "pyproject.toml": '[project]\nname = "sample-mono"\nversion = "0.1.0"\n',
        "tests/conftest.py": (
            "import pathlib, sys\n"
            "sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'src'))\n"
        ),
        "src/pkg/__init__.py": "",
        "src/pkg/alpha.py": "VALUE = 1\n",
        "src/pkg/beta.py": "LIMIT = 10\n",
        "tests/unit/test_alpha.py": (
            "from pkg import alpha, beta\n"
            "def test_alpha_within_limit():\n"
            "    assert alpha.VALUE <= beta.LIMIT\n"
        ),
        "tests/unit/test_beta.py": (
            f"def test_beta_only():\n    assert {not beta_fails}\n"
        ),
        "tests/integration/test_slow_suite.py": (
            f"def test_integration_only():\n    assert {not integ_fails}\n"
        ),
        "tests/governance_ci/test_core_gov.py": "def test_core_gov():\n    assert True\n",
        "tests/governance_ci/test_full_only_gov.py": (
            f"def test_full_gov_only():\n    assert {not extra_gov_fails}\n"
        ),
    }
    base = _push_branch_commit(work, base, "main", seed_files, "seed monorepo")
    head = _push_branch_commit(work, base, "topic", {"src/pkg/alpha.py": "VALUE = 5\n"}, "update alpha")
    live = _push_branch_commit(
        work,
        base,
        "main",
        {
            "src/pkg/beta.py": f"LIMIT = {beta_limit_on_main}\n",
            "tests/unit/test_alpha_consumer.py": (
                "from pkg import alpha, beta\n"
                "def test_consumer_sees_combined_tree():\n"
                "    assert alpha.VALUE <= beta.LIMIT\n"
            ),
        },
        "advance main",
    )
    cfg = {
        "verify": {
            "strategy": "python_monorepo",
            "executor": "local_sandbox",
            "repo_path": str(bare),
            "pytest_argv": [sys.executable, "-m", "pytest", "-q"],
            "governance_dir": "tests/governance_ci",
            "core_governance_tests": ["tests/governance_ci/test_core_gov.py"],
        },
        "merge": {"strategy": "squash", "target_branch": "main", "local_only": True},
    }
    app = _setup_app(tmp_path, bare, extra_cfg=cfg)
    app.tasks.add_task("demo", TaskSpec("T", "Update alpha", owned_paths=("src/pkg/alpha.py",)))
    claim = app.tasks.claim_task("demo", "T", owner_thread="dev", harness="codex")
    return app, bare, work, claim, head, live


@pytest.mark.parametrize("valid", [True, False])
def test_monorepo_integration_tree_stays_targeted_and_checks_combined_tree_fresh(tmp_path, monkeypatch, valid):
    app, bare, _, claim, head, live = _monorepo_fixture(tmp_path, beta_limit_on_main=6 if valid else 3)
    recorded_calls = []
    orig_build = app.verifier.build_run_spec
    orig_exec = app.verifier.execute_spec

    def spy_build(*args, **kwargs):
        plan = orig_build(*args, **kwargs)
        recorded_calls.append(("build", kwargs.get("commit_sha"), kwargs.get("mode"), kwargs.get("changed_files")))
        return plan

    def spy_exec(spec, plan, **kwargs):
        recorded_calls.append(("exec", plan.commit_sha, kwargs.get("mode"), kwargs.get("allow_reuse")))
        return orig_exec(spec, plan, **kwargs)

    monkeypatch.setattr(app.verifier, "build_run_spec", spy_build)
    monkeypatch.setattr(app.verifier, "execute_spec", spy_exec)

    op = execute(app, claim, head)
    proof = op.result["merge_preview"]
    assert proof["basis"] == "integration_tree"
    assert proof["verification_mode"] == "targeted"
    assert proof["base_sha"] == live and proof["commit_sha"] == head
    assert proof["verified_commit"] != head

    integration_commit = proof["verified_commit"]
    assert ("build", integration_commit, "targeted", ("src/pkg/alpha.py",)) in recorded_calls
    assert ("exec", integration_commit, "targeted", False) in recorded_calls

    summary = _run_summary(app, proof["run_id"])
    assert summary["mode"] == "targeted"
    assert "explicit_full_suite_mode" not in summary["reasons"]
    steps_by_name = {step["name"]: step for step in summary["steps"]}
    assert set(steps_by_name) == {"fast", "governance"}
    assert "integration" not in steps_by_name
    fast_argv = steps_by_name["fast"]["argv"]
    assert "tests/unit/test_alpha.py" in fast_argv
    assert "tests/unit/test_alpha_consumer.py" in fast_argv
    assert "tests/unit/test_beta.py" not in fast_argv and "tests/unit" not in fast_argv
    assert steps_by_name["fast"]["cached"] is False
    gov_argv = steps_by_name["governance"]["argv"]
    assert gov_argv[-1] == "tests/governance_ci/test_core_gov.py"
    assert "tests/governance_ci" not in gov_argv

    if valid:
        assert op.state == "succeeded", op.error
        assert proof["verification_status"] == "passed"
        assert proof["tree_oid"] == _git(bare, "rev-parse", "main^{tree}")
    else:
        assert op.state == "failed" and op.result["error_code"] == "integration_check_failed"
        assert proof["verification_status"] == "failed"
        assert _git(bare, "rev-parse", "main") == live


def test_integration_tree_respects_path_filtered_commands_and_omits_copy_sources(tmp_path):
    bare, work, base = _init_bare_and_work(tmp_path)
    template = "\n".join(f"LINE_{i} = {i}" for i in range(40)) + "\n"
    base = _push_branch_commit(
        work,
        base,
        "main",
        {"src/a/one.py": "a = 1\n", "src/b/template.py": template, "src/b/other.py": "b = 1\n"},
        "seed",
    )
    head = _push_branch_commit(
        work,
        base,
        "topic",
        {"src/a/one.py": "a = 2\n", "src/a/copied.py": template},
        "copy template into a",
    )
    live = _push_branch_commit(work, base, "main", {"src/b/other.py": "b = 2\n"}, "advance b")
    cfg = {
        "verify": {
            "executor": "local_sandbox",
            "repo_path": str(bare),
            "commands": [
                {"name": "check-a", "cmd": [sys.executable, "-c", "import pathlib; assert pathlib.Path('src/a/copied.py').exists()"], "paths": ["src/a/**"]},
                {"name": "check-b", "cmd": [sys.executable, "-c", "raise SystemExit('unexpected check-b')"], "paths": ["src/b/**"]},
                {"name": "check-all", "cmd": [sys.executable, "-c", "print('ok')"]},
            ],
        },
        "merge": {"strategy": "squash", "target_branch": "main", "local_only": True},
    }
    app = _setup_app(tmp_path, bare, extra_cfg=cfg)
    app.tasks.add_task("demo", TaskSpec("T", "Modify a", owned_paths=("src/a/", "src/b/template.py")))
    claim = app.tasks.claim_task("demo", "T", owner_thread="dev", harness="codex")

    op = execute(app, claim, head)
    assert op.state == "succeeded", op.error
    proof = op.result["merge_preview"]
    assert proof["basis"] == "integration_tree"
    assert proof["verification_mode"] == "targeted"
    assert proof["base_sha"] == live
    summary = _run_summary(app, proof["run_id"])
    assert summary["mode"] == "targeted"
    assert [s["name"] for s in summary["steps"]] == ["check-a", "check-all"]


def test_explicit_full_mode_preserves_full_plan_and_execution_on_integration_tree(tmp_path):
    app, bare, _, claim, head, live = _monorepo_fixture(
        tmp_path, beta_limit_on_main=6, beta_fails=False, integ_fails=False, extra_gov_fails=False,
    )
    receipt = _land(app, claim, head)
    assert receipt.status == 202, receipt.body
    op_id = receipt.body["operation"]["operation_id"]
    with app.db.write() as conn:
        row = conn.execute(
            "SELECT payload_inline FROM operations WHERE project_id = 'demo' AND operation_id = ?",
            (op_id,),
        ).fetchone()
        payload = json.loads(row["payload_inline"])
        payload["mode"] = "full"
        conn.execute(
            "UPDATE operations SET payload_inline = ? WHERE project_id = 'demo' AND operation_id = ?",
            (json.dumps(payload), op_id),
        )
    assert WorkerPool(app).run_once(run_maintenance=False)
    op = app.ops.get("demo", op_id)
    assert op.state == "succeeded", op.error
    proof = op.result["merge_preview"]
    assert proof["basis"] == "integration_tree"
    assert proof["verification_mode"] == "full"
    assert proof["base_sha"] == live
    summary = _run_summary(app, proof["run_id"])
    assert summary["mode"] == "full"
    assert "explicit_full_suite_mode" in summary["reasons"]
    steps_by_name = {step["name"]: step for step in summary["steps"]}
    assert {"fast", "integration", "governance"} <= set(steps_by_name)
    assert "tests/unit" in steps_by_name["fast"]["argv"]
    assert "tests/integration" in steps_by_name["integration"]["argv"]
    assert "tests/governance_ci" in steps_by_name["governance"]["argv"]

    # Explicit verify --mode full remains unaffected and runs the complete suite.
    verify_op, _ = app.ops.submit(
        project_id="demo",
        operation_id="verify-full:main",
        aggregate_key="sched:daily-full",
        kind="verify",
        payload={"commit_sha": _git(bare, "rev-parse", "main"), "changed_files": [], "mode": "full", "allow_reuse": False},
        authority={"principal": "operator"},
    )
    assert WorkerPool(app).run_once(run_maintenance=False)
    vop = app.ops.get("demo", verify_op.operation_id)
    assert vop.state == "succeeded", vop.error
    vsummary = _run_summary(app, vop.result["run_id"])
    assert vsummary["mode"] == "full" and "explicit_full_suite_mode" in vsummary["reasons"]


def test_merge_introducing_new_paths_stops_before_ci(tmp_path, monkeypatch):
    bare, work, base = _init_bare_and_work(tmp_path)
    old, new = "docs/note.md", "src/renamed.py"
    original = "".join(f"line_{i} = {i}\n" for i in range(40))
    base = _push_branch_commit(work, base, "main", {old: original}, "seed")
    head = _push_branch_commit(work, base, "topic", {old: original.replace("line_0 = 0", "line_0 = 1")}, "edit doc")
    cfg = {
        "verify": {
            "executor": "local_sandbox",
            "repo_path": str(bare),
            "commands": [{"name": "check", "cmd": [sys.executable, "-c", "print('ok')"]}],
        },
        "merge": {"strategy": "squash", "target_branch": "main", "local_only": True},
    }
    app = _setup_app(tmp_path, bare, extra_cfg=cfg)
    app.tasks.add_task("demo", TaskSpec("T", "Modify doc", owned_paths=(old, new)))
    claim = app.tasks.claim_task("demo", "T", owner_thread="dev", harness="codex")
    receipt = _land(app, claim, head)
    assert receipt.status == 202, receipt.body
    assert receipt.body["changed_files"] == [old]

    # Main renames docs/note.md -> src/renamed.py before worker runs; clean 3-way merge retargets the edit.
    _git(work, "checkout", "-b", "rename-on-main", base)
    (work / "src").mkdir()
    _git(work, "mv", old, new)
    _git(work, "commit", "-m", "rename to src")
    _git(work, "push", "origin", "rename-on-main:refs/heads/main")
    moved = _git(bare, "rev-parse", "main")

    def forbidden(*a, **kw):
        pytest.fail("CI should not start when merge introduces new paths")

    monkeypatch.setattr(app.verifier, "run_for_project", forbidden)
    assert WorkerPool(app).run_once(run_maintenance=False)
    op = app.ops.get("demo", receipt.body["operation"]["operation_id"])
    assert op.state == "failed"
    assert op.result["error_code"] == "requires_rebase"
    assert op.result["projected_paths"] == [new]
    assert op.result["base_sha"] == moved
    assert _git(bare, "rev-parse", "main") == moved
