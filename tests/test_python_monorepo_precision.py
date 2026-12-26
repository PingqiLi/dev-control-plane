"""Bare Git regression cases for scoped inputs, reverse imports and worker tuning."""

from pathlib import Path

import pytest

from dcp.plugins import python_monorepo_cache as cache
from dcp.plugins.python_monorepo import PythonMonorepoVerifyProvider
from test_python_monorepo_cache_and_sharding import _commit, _git, _init_repo, _make_spec


def _bare(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    work = tmp_path / "work"
    _init_repo(work)
    sha = _commit(work, files, "initial")
    bare = tmp_path / "repo.git"
    _git(work, "clone", "--bare", str(work), str(bare))
    return bare, sha


def _fast(repo: Path, sha: str, *paths: str, **verify):
    plan = PythonMonorepoVerifyProvider().build_run_spec(
        _make_spec(repo, verify), aggregate_key="task:precision", commit_sha=sha, changed_files=paths,
    )
    return next(command for command in plan.commands if command.name == "fast")


def test_external_dependencies_do_not_expand_unnamed_members(tmp_path):
    path = "packages/client/tests/test_use.py"
    repo, sha = _bare(tmp_path, {
        path: "import client\n",
        "packages/client/pyproject.toml": (
            '[project]\nname="client"\n'
            'dependencies=["pydantic>=2", "sqlalchemy", "By.Dir", "by-package"]\n'
        ),
        "packages/client/src/client.py": "import implicit\n",
        "packages/by_dir/src/one.py": "",
        "packages/other/src/by_package/__init__.py": "",
        "packages/helper/src/implicit.py": "from nested import value\n",
        "packages/transitive/src/nested.py": "value = 1\n",
        "packages/unrelated/src/unrelated.py": "",
    })
    inputs = _fast(repo, sha, path).input_paths
    assert {p for p in inputs if p.endswith("/src")} == {
        f"packages/{m}/src" for m in ("client", "by_dir", "other", "helper", "transitive")
    }


def test_unresolved_explicit_workspace_source_stays_conservative(tmp_path):
    path = "packages/client/tests/test_use.py"
    repo, sha = _bare(tmp_path, {
        path: "import client\n",
        "packages/client/src/client.py": "",
        "packages/client/pyproject.toml": (
            '[project]\nname="client"\n[tool.uv.sources]\nmissing={workspace=true}\n'
        ),
        "packages/helper/src/helper.py": "",
    })
    assert "packages/helper/src" in _fast(repo, sha, path).input_paths


def test_graph_and_import_scans_reused_only_for_same_snapshot(tmp_path, monkeypatch):
    path = "packages/client/tests/test_use.py"
    source = "packages/client/src/client.py"
    repo, sha = _bare(tmp_path, {
        path: "import client\n",
        source: "import first\n",
        "packages/client/pyproject.toml": '[project]\nname="client"\n',
        "packages/a/src/first.py": "",
        "packages/b/src/second.py": "",
    })
    calls = []
    run = cache._run_git_raw

    def tracked(repo, args, **kwargs):
        calls.append(args[0])
        return run(repo, args, **kwargs)

    monkeypatch.setattr(cache, "_run_git_raw", tracked)
    before = _fast(repo, sha, path).input_paths
    assert "packages/a/src" in before and "packages/b/src" not in before
    assert {"ls-tree", "grep"} <= set(calls)
    calls.clear()
    assert _fast(repo, sha, path).input_paths == before
    assert not calls

    work = tmp_path / "work"
    new_sha = _commit(work, {source: "import second\n"}, "change implicit dependency")
    _git(work, "push", str(repo), "main")
    after = _fast(repo, new_sha, path).input_paths
    assert "packages/b/src" in after and "packages/a/src" not in after
    assert _fast(repo, sha, path).input_paths == before


def test_reverse_import_boundaries_and_mirrors(tmp_path):
    selected = {
        "alias": "import pkg.data as module",
        "child": "from pkg.data.sub import fn",
        "parent": "from pkg import data, other",
        "group": "from pkg import (\n    research as r,\n)",
        "multi": "import os, pkg.research# comment",
        "hop": "from pkg import helper",
        "pkg/test_file_reader_case.py": "",
    }
    rejected = {
        "suffix": "import pkg.data_pit",
        "long": "from pkg.research_program import item",
        "parent_suffix": "from pkg import data_pit",
        "comment": "# import pkg.data",
        "literal": 'example = "from pkg import research"',
        "docstring": '"""Example\nimport pkg.data\n"""',
        "false_hop": "import pkg.unrelated",
        "pkg/test_data_case.py": "",
        "pkg/test_file_readers.py": "",
        "pkg/test_profile_reader.py": "",
    }

    def name(key):
        return "tests/unit/" + (key if "/" in key else f"test_{key}.py")

    sources = ("src/pkg/data.py", "src/pkg/research.py", "src/pkg/file_reader.py")
    repo, sha = _bare(tmp_path, {
        **dict.fromkeys(sources, ""),
        "src/pkg/helper.py": "from pkg import data\n",
        "src/pkg/unrelated.py": "import pkg.data_pit\n",
        **{name(k): v + "\n" for k, v in (selected | rejected).items()},
    })
    argv = _fast(repo, sha, *sources).argv
    assert {arg for arg in argv if arg.endswith(".py")} == {name(k) for k in selected}


@pytest.mark.parametrize(("sizes", "parallel"), [
    ((40959,), False), ((40960,), True), ((10, 10), False), ((20000, 20960), True),
])
def test_xdist_uses_combined_git_blob_sizes(tmp_path, sizes, parallel):
    files = {f"tests/unit/test_{i}.py": "#" * size for i, size in enumerate(sizes)}
    repo, sha = _bare(tmp_path, files)
    argv = _fast(repo, sha, *files, pytest_argv=["pytest", "-n", "4", "-q"]).argv
    assert ("-n" in argv) is parallel
    assert ("4" in argv) is parallel


@pytest.mark.parametrize("failure", ["ls-tree", "grep"])
def test_failed_inspection_is_not_cached(tmp_path, monkeypatch, failure):
    path = "packages/client/tests/test_use.py"
    repo, sha = _bare(tmp_path, {
        path: "import client\n",
        "packages/client/src/client.py": "import helper\n",
        "packages/helper/src/helper.py": "",
    })
    run = cache._run_git_raw
    with monkeypatch.context() as patch:
        def fail_read(repo, args, **kwargs):
            return None if args[0] == failure else run(repo, args, **kwargs)

        patch.setattr(cache, "_run_git_raw", fail_read)
        assert _fast(repo, sha, path).input_paths == ()
    assert "packages/helper/src" in _fast(repo, sha, path).input_paths


def test_fast_shards_tune_workers_independently(tmp_path):
    small = "tests/unit/test_small.py"
    large = "tests/unit/test_large.py"
    repo, sha = _bare(tmp_path, {small: "# tiny", large: "#" * 50000})
    spec = _make_spec(repo, {
        "targeted_fast_shard_threshold": 1,
        "pytest_argv": ["pytest", "-nauto"],
    })
    plan = PythonMonorepoVerifyProvider().build_run_spec(
        spec, aggregate_key="task:shards", commit_sha=sha, changed_files=(small, large),
    )
    assert {cmd.argv[-1]: "-nauto" in cmd.argv for cmd in plan.commands} == {
        small: False, large: True,
    }
