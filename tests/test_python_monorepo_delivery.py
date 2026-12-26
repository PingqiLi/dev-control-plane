"""Regression checks for mandatory lanes and Python test-package dependencies."""
import sys

import pytest

from dcp.core import TaskSpec
from dcp.plugins.python_test_inputs import collect_test_cache_inputs
from dcp.server import WorkerPool
from test_land_fencing import _git, _init_bare_and_work, _push_branch_commit
from test_path_scope_option_c import _land, _setup_app


def _project(tmp_path, bare, **config):
    app = _setup_app(tmp_path, bare, extra_cfg={"verify": {
        "repo_path": str(bare), "strategy": "python_monorepo", "executor": "local_sandbox",
        "pytest_argv": [sys.executable, "-m", "pytest", "-q"], **config,
    }})
    spec = app.projects.get("demo").spec
    return app, spec, app.plugins.get(spec.adapter)


def test_changed_package_initializer_blocks_land_but_unrelated_edit_hits_cache(tmp_path):
    bare, work, base = _init_bare_and_work(tmp_path)
    path = "tests/unit/test_readme.py"
    initializer = "tests/unit/__init__.py"
    files = {path: "from . import VALUE\ndef test_readme(): assert VALUE == 1\n"}
    base = _push_branch_commit(work, base, "main", {
        "tests/__init__.py": "", initializer: "VALUE = 1\n",
    }, "package")
    first = _push_branch_commit(work, base, "first", files, "initial test")
    other = _push_branch_commit(work, base, "main", {"docs.md": "other"}, "unrelated change")
    sibling = _push_branch_commit(work, other, "sibling", files, "same test")
    live = _push_branch_commit(work, other, "main", {initializer: "VALUE = 2\n"}, "change package")
    head = _push_branch_commit(work, live, "candidate", files, "same test on changed base")
    app, spec, plugin = _project(tmp_path, bare)

    def verify(sha):
        return app.verifier.run_for_project(
            spec, plugin, commit_sha=sha, aggregate_key="task:A", changed_files=(path,),
        )

    original = verify(first)
    assert original.status == "passed"
    hit = verify(sibling)
    assert hit.steps[0].cached and hit.steps[0].reuse_reason == "lane_cache"
    assert hit.steps[0].reused_from_run_id == original.run_id
    assert verify(sibling).steps[0].to_dict()["reused_from_run_id"] == original.run_id

    app.tasks.add_task("demo", TaskSpec("T", "Test change", owned_paths=(path,)))
    claim = app.tasks.claim_task("demo", "T", owner_thread="dev", harness="codex")
    reply = _land(app, claim, head)
    assert reply.status == 202
    assert WorkerPool(app).run_once(run_maintenance=False)
    op = app.ops.get("demo", reply.body["operation"]["operation_id"])
    step, = op.result["decision"]["verification"]["steps"]
    assert op.state == "failed" and not step["cached"] and "assert 2 == 1" in step["tail_excerpt"]
    assert _git(bare, "rev-parse", "main") == live
    assert app.tasks.get("demo", "T").state != "done"


def test_package_reexports_and_unparseable_dependencies(tmp_path):
    bare, work, base = _init_bare_and_work(tmp_path)
    path = "tests/unit/nested/test_value.py"
    imported = {
        "tests/__init__.py": "from .helper import VALUE\n",
        "tests/helper.py": "VALUE = 1\n",
        "tests/unit/__init__.py": "from .. import VALUE\n",
        "tests/unit/nested/__init__.py": "",
    }
    sha = _push_branch_commit(work, base, "main", {
        **imported, path: "from .. import VALUE\n",
    }, "nested package")
    assert set(imported) <= set(collect_test_cache_inputs(bare, sha, [path], require_complete=True))
    for source in ("def syntax(:", "from .unknown import thing", "m = __import__('dynamic')", "m = __import__(mod_name)"):
        broken = _push_branch_commit(work, sha, "branch", {"tests/__init__.py": source}, "unknown dependency")
        assert collect_test_cache_inputs(bare, broken, [path], require_complete=True) is None
    for literal in ("m = __import__('hashlib')", "m = __import__('tests.helper')", "import importlib\nm = importlib.import_module('tests.helper')"):
        ok = _push_branch_commit(work, sha, "branch-lit", {"tests/__init__.py": literal}, "static literal import")
        deps = collect_test_cache_inputs(bare, ok, [path], require_complete=True)
        assert deps is not None
        if "tests.helper" in literal:
            assert "tests/helper.py" in deps


@pytest.mark.parametrize("path", ["docs/intro.md", "web/app.ts"])
def test_shortcuts_preserve_and_execute_both_mandatory_lanes(tmp_path, path):
    bare, work, base = _init_bare_and_work(tmp_path)
    unit, integration = "tests/unit/test_contract.py", "tests/integration/test_db.py"
    base = _push_branch_commit(work, base, "main", {
        unit: "def test_contract(): assert False, 'unit contract'\n",
        integration: "def test_db(): assert False, 'database contract'\n",
        "tests/gov/test_policy.py": "def test_policy(): assert True\n",
    }, "contracts")
    head = _push_branch_commit(work, base, "candidate", {path: "change"}, "edit one file")
    app, spec, plugin = _project(
        tmp_path, bare, ownership_map={path.split("/")[0] + "/": [unit, integration]},
        frontend_prefixes=["web/"], frontend_argv=[sys.executable, "-c", "pass"],
        governance_dir="tests/gov", fail_fast=False,
    )
    plan = app.verifier.build_run_spec(
        spec, plugin, commit_sha=head, aggregate_key="task:A", changed_files=(path,),
    )
    commands = {cmd.name: cmd.argv for cmd in plan.commands}
    assert unit in commands["fast"] and integration in commands["integration"]
    assert "governance" in commands and ("frontend" in commands) == path.startswith("web/")
    assert sum("mandatory=1,t0=0,ownership=1" in reason for reason in plan.reasons) == 2
    result = app.verifier.execute_spec(spec, plan)
    failures = {step.name: step.tail_excerpt for step in result.steps if not step.passed}
    assert result.status == "failed" and set(failures) == {"fast", "integration"}
    assert "unit contract" in failures["fast"] and "database contract" in failures["integration"]
