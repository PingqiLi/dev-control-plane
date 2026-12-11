"""Exercise the wiring guard against real commit trees and both registered adapters."""

import json
import subprocess
from pathlib import Path

import pytest

from dcp.core.errors import ValidationError
from dcp.core.projects import ProjectSpec
from dcp.plugins import default_registry
from dcp.plugins.python_monorepo import inspect_python_wiring_in_git


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "config", "user.name", "Wiring Test")
    git(tmp_path, "config", "user.email", "wiring@example.org")
    git(tmp_path, "config", "commit.gpgsign", "false")
    return tmp_path


def commit(repo: Path, files: dict[str, str]) -> str:
    for path, source in files.items():
        dest = repo / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(source, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "fixture")
    return git(repo, "rev-parse", "HEAD")


def orphan(path: str) -> dict[str, str]:
    return {
        "file": path,
        "module_stem": Path(path).stem,
        "reason": "newly added production module has zero non-test references",
    }


def test_only_non_test_references_in_commit_count(repo: Path) -> None:
    path = "src/demo/unwired.py"
    sha = commit(repo, {
        path: "class unwired: pass\n",
        "services/scheduler.py": "",
        "deploy/runner": "from services import scheduler\n",
        "tests/check.py": "import unwired\n",
        "test/check.py": "import unwired\n",
        "src/demo/tests/check.py": "import unwired\n",
        "src/demo/test_routes.py": "import unwired\n",
        "src/demo/routes_test.py": "import unwired\n",
        "scripts/build": "unwired\n",
        "docs/index.md": "unwired\n",
        "src/demo/cli.py": "",
        "apps/demo/__main__.py": "",
        "domains/demo/migrations/001.py": "",
        "packages/demo/old_versions/002.py": "",
    })
    (repo / "deploy/runner").write_text("import unwired\n")
    assert inspect_python_wiring_in_git(repo, sha) == {
        "ok": False, "commit_sha": sha, "checked_new_modules": 2,
        "orphan_modules": [orphan(path)], "hollow_kwargs": [],
    }
    assert inspect_python_wiring_in_git(repo, sha, ("services/scheduler.py",))["ok"]
    disabled = inspect_python_wiring_in_git(repo, sha, config={"check_new_module_importers": False})
    assert disabled["ok"] and disabled["checked_new_modules"] == 0


def test_changed_paths_and_configured_prefixes(repo: Path) -> None:
    commit(repo, {"lib/old.py": ""})
    sha = commit(repo, {
        "lib/old.py": "# existing module\n",
        "lib/new_plugin.py": "",
        "lib/bootstrap.py": "",
        "lib/fixtures/caller.py": "import new_plugin\n",
        "library/other.py": "",
    })
    cfg = {
        "production_prefixes": [" ./lib/ "], "test_prefixes": ["lib/fixtures"],
        "entrypoint_exempt_globs": ["lib/boot*.py"],
    }
    result = inspect_python_wiring_in_git(repo, sha, config=cfg)
    assert result["checked_new_modules"] == 1
    assert result["orphan_modules"] == [orphan("lib/new_plugin.py")]
    assert inspect_python_wiring_in_git(repo, sha, ("lib/old.py",), cfg)["checked_new_modules"] == 0


def test_merge_compares_with_first_parent(repo: Path) -> None:
    commit(repo, {"README": ""})
    git(repo, "checkout", "-b", "feature")
    commit(repo, {"src/feature.py": ""})
    git(repo, "checkout", "main")
    commit(repo, {"src/existing.py": ""})
    git(repo, "merge", "--no-ff", "--no-edit", "feature")
    result = inspect_python_wiring_in_git(repo, git(repo, "rev-parse", "HEAD"))
    assert result["checked_new_modules"] == 1
    assert result["orphan_modules"] == [orphan("src/feature.py")]


def test_hollow_kwargs_report_only_empty_literals_in_matching_calls(repo: Path) -> None:
    path = "src/backend/main.py"
    commit(repo, {path: "", "src/backend/gone.py": "call(rows=[])\n"})
    git(repo, "rm", "src/backend/gone.py")
    sha = commit(repo, {
        path: (
            "rows = []\n"
            "submit(\n"
            "    rows=[],\n"
            "    options={},\n"
            ")\n"
            "submit(rows=rows, options={'id': 1})\n"
            "submit(rows=[1], options=dict(), other=[], **{})\n"
            "submit(rows=(), options={**rows})\n"
            "# submit(rows=[])\n"
        ),
        "src/web/main.py": "submit(rows=[])\n",
        "src/backend/tests/helpers.py": "submit(rows=[])\n",
    })
    (repo / path).write_text("submit(rows=rows)\n")
    cfg = {
        "forbid_empty_literal_kwargs": [" rows ", "options", ""],
        "hollow_kwarg_path_prefixes": ["src/backend"],
        "check_new_module_importers": False,
    }
    expected = [
        {"file": path, "line": 3, "kwarg": "rows"},
        {"file": path, "line": 4, "kwarg": "options"},
    ]
    for paths in ((), (path, "src/backend/gone.py", path)):
        result = inspect_python_wiring_in_git(repo, sha, paths, cfg)
        assert result == {
            "ok": False, "commit_sha": sha, "checked_new_modules": 0,
            "orphan_modules": [], "hollow_kwargs": expected,
        }
    clean = commit(repo, {path: "submit(rows=rows, options=options)\n"})
    assert inspect_python_wiring_in_git(repo, clean, config=cfg)["ok"]


@pytest.mark.parametrize("adapter", ["generic.v1"])
def test_registered_merge_and_acceptance_policies(repo: Path, adapter: str) -> None:
    path = "src/plugin.py"
    sha = commit(repo, {path: "submit(rows=[])\n"})
    manual = {"name": "schema", "command": ["check-schema"]}
    guard = {"forbid_empty_literal_kwargs": ["rows"]}
    spec = ProjectSpec(
        project_id="demo", provider="local", host="localhost", repository_id="demo",
        repository_slug="org/demo", default_branch="main", adapter=adapter,
        config={
            "verify": {"repo_path": str(repo)},
            "merge": {"wiring_guard": dict(guard)},
            "review": {"post_land": {
                "wiring_guard": dict(guard),
                "mechanical_checks": [manual],
                "human_signoff_items": [" goal-1 ", ""],
            }},
        },
    )
    plugin = default_registry().get(adapter)
    verifier = plugin.acceptance
    assert verifier is not None
    assert verifier.requires_human_signoff(spec, "task", ("goal-1", "goal-2"))
    assert not verifier.requires_human_signoff(spec, "goal-1", ("goal-2", ""))

    # An acceptance probe defaults on when configured. Merge enforcement requires opt-in.
    plugin.merge.validate_merged_commit(spec, merged_commit_sha=sha, changed_files=(path,))
    checks = verifier.build_mechanical_checks(spec, task_ids=("task",), head_sha=sha)
    assert len(checks) == 2 and checks[0] == manual
    assert checks[1]["name"] == "python-wiring-probe"
    findings = {"orphan_modules": [orphan(path)], "hollow_kwargs": [{"file": path, "line": 1, "kwarg": "rows"}]}
    summary = checks[1]["summary"]
    assert summary.startswith("FAIL ")
    assert json.loads(summary.removeprefix("FAIL ")) == findings
    spec.config["merge"]["wiring_guard"]["enabled"] = True
    with pytest.raises(ValidationError) as error:
        plugin.merge.validate_merged_commit(spec, merged_commit_sha=sha, changed_files=(path,))
    assert summary in str(error.value)

    fixed = commit(repo, {path: "submit(rows=rows)\n", "src/main.py": "import plugin\n"})
    plugin.merge.validate_merged_commit(spec, merged_commit_sha=fixed, changed_files=(path, "src/main.py"))
    assert verifier.build_mechanical_checks(spec, task_ids=(), head_sha=fixed)[1]["summary"].startswith("PASS")
    for missing in ("", "f" * 40):
        assert verifier.build_mechanical_checks(spec, task_ids=(), head_sha=missing) == [manual]
    spec.config["review"]["post_land"]["wiring_guard"]["enabled"] = False
    assert verifier.build_mechanical_checks(spec, task_ids=(), head_sha=sha) == [manual]
    spec.config["review"]["post_land"]["wiring_guard"]["enabled"] = True
    spec.config["verify"]["repo_path"] = str(repo / "absent")
    assert verifier.build_mechanical_checks(spec, task_ids=(), head_sha=sha) == [manual]
    plugin.merge.validate_merged_commit(spec, merged_commit_sha=sha, changed_files=(path,))
