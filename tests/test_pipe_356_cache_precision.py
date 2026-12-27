"""Regression coverage for subtree reuse, exact extra imports and PG worker tuning."""

import subprocess

import pytest

from dcp.executors.workspace import WorkspaceManager
from dcp.plugins import python_monorepo_cache as cache
from dcp.plugins import python_test_inputs as inputs
from dcp.plugins.python_monorepo import PythonMonorepoVerifyProvider
from test_python_monorepo_cache_and_sharding import _commit, _init_repo, _make_spec
from test_python_monorepo_precision import _fast


def test_large_deep_test_web_uses_new_defaults(tmp_path):
    _init_repo(tmp_path)
    selected = "tests/test_web.py"
    helpers = {f"tests/helper_{i}.py": "" for i in range(270)}
    helpers.update({f"tests/helper_{i}.py": f"import helper_{i + 1}\n" for i in range(10)})
    imports = "".join(f"import helper_{i}\n" for i in (0, *range(11, 270)))
    sha = _commit(tmp_path, {selected: imports, **helpers}, "test web")
    analysis = inputs.analyze_test_cache_inputs(tmp_path, sha, [selected], require_complete=True)
    assert analysis is not None and helpers.keys() <= set(analysis.test_files)
    collect = inputs.collect_test_cache_inputs
    assert collect(tmp_path, sha, [selected], require_complete=True) == analysis.test_files
    assert collect(tmp_path, sha, [selected], require_complete=True, max_depth=8) is None
    assert collect(tmp_path, sha, [selected], require_complete=True, max_files=256) is None


def test_test_listing_reuses_subtrees_and_tracks_optional_fixtures(tmp_path, monkeypatch):
    _init_repo(tmp_path)
    path = "tests/test_example.py"
    first = _commit(tmp_path, {path: ""}, "tests")
    second = _commit(tmp_path, {"other": "edit"}, "unrelated")
    third = _commit(tmp_path, {"conftest.py": ""}, "new ancestor")
    fourth = _commit(tmp_path, {"tests/helper.py": ""}, "new helper")
    calls = []
    read = inputs._read_py_files

    def tracked(*args, **kwargs):
        calls.append(args[1])
        if len(calls) == 1:
            raise subprocess.TimeoutExpired("git", 15)
        return read(*args, **kwargs)

    monkeypatch.setattr(inputs, "_read_py_files", tracked)

    def listing(sha):
        return inputs._list_repo_py_files(tmp_path, sha, ("tests", path, "conftest.py"))

    assert not listing(first)
    assert listing(first) == listing(second) == {path}
    assert listing(third) == {path, "conftest.py"}
    assert "tests/helper.py" in listing(fourth)
    assert listing("HEAD") == listing("HEAD")
    assert calls == [first, first, third, fourth, "HEAD", "HEAD"]


def test_source_scan_reuses_only_unchanged_directory_oids(tmp_path, monkeypatch):
    _init_repo(tmp_path)
    path = "src/client.py"
    first = _commit(tmp_path, {path: "import other\n"}, "source")
    second = _commit(tmp_path, {"docs/info": ""}, "unrelated")
    third = _commit(tmp_path, {path: ""}, "remove dependency")
    calls = []
    run = cache._run_git_raw

    def tracked(repo, args, **kwargs):
        if args[0] == "grep":
            calls.append(args)
        return run(repo, args, **kwargs)

    monkeypatch.setattr(cache, "_run_git_raw", tracked)

    def scan(sha):
        return cache._scan_snapshot_dir(
            tmp_path, sha, "src", (("other", frozenset({"packages/other"})),), frozenset({"tests"}), "src",
        )

    assert first != second
    assert scan(first).owners == scan(second).owners == {"packages/other"}
    assert len(calls) == 1
    assert not scan(third).owners
    assert len(calls) == 2
    assert scan("HEAD") == scan("HEAD")
    assert len(calls) == 4


_TEST = "packages/client/tests/test_client.py"
_SOURCE = "packages/client/src/client.py"
_HELPER = "tools/sub/helper.py"
_DYNAMIC = "import importlib\nimportlib.import_module(name)\n"


def _workspace(repo, statement="from tools.sub.helper import VAL", *, from_test=False, helper="VAL = 1\n"):
    _init_repo(repo)
    return _commit(repo, {
        _TEST: statement if from_test else "import client\n",
        _SOURCE: "" if from_test else statement,
        "packages/unrelated/src/unrelated.py": "",
        "packages/shared/src/shared.py": "",
        "tools/__init__.py": "",
        "tools/sub/__init__.py": "",
        _HELPER: helper,
        "tools/unrelated_dynamic.py": "import unrelated\n" + _DYNAMIC,
    }, "workspace")


@pytest.mark.parametrize(("statement", "from_test"), [
    ("from tools.sub.helper import VAL", False),
    ("from tools.sub import helper", True),
    ("import tools.sub.helper", True),
    ("from tools.sub import helper", False),
    ("importlib.import_module('tools.sub.helper')", False),
])
def test_exact_extras_follow_relative_transitive_and_member_imports(tmp_path, monkeypatch, statement, from_test):
    _workspace(tmp_path, statement, from_test=from_test, helper="from . import sibling\nVAL = 1\n")
    sha = _commit(tmp_path, {
        "tools/sub/sibling.py": "from tools.sub import helper\nfrom support import util\n",
        "support/util.py": "import shared\n",
    }, "relative cycle and another top-level package")
    visited = []
    extract = cache._ast_extract_source_imports

    def tracked(source, path, *args, **kwargs):
        visited.append(path)
        return extract(source, path, *args, **kwargs)

    monkeypatch.setattr(cache, "_ast_extract_source_imports", tracked)
    paths = set(_fast(tmp_path, sha, _TEST).input_paths)
    assert {
        "packages/client/src", "packages/shared/src", "tools/__init__.py", "tools/sub/__init__.py",
        _HELPER, "tools/sub/sibling.py", "support/util.py",
    } <= paths
    assert not paths.intersection({"tools", "support", "packages/unrelated/src", "tests"})
    assert "tools/unrelated_dynamic.py" not in visited
    visited.clear()
    other = _commit(tmp_path, {"notes": "unrelated"}, "same trees")
    assert set(_fast(tmp_path, other, _TEST).input_paths) == paths
    assert not visited


def test_exact_extra_hash_covers_only_reached_modules_and_initializers(tmp_path):
    repo = tmp_path / "repo"
    sha = _workspace(repo)
    workspace = WorkspaceManager(tmp_path / "workspace")

    def digest(commit):
        paths = _fast(repo, commit, _TEST).input_paths
        assert paths and "tools" not in paths
        return workspace.subtree_hash("mono", repo, commit, paths)

    before = digest(sha)
    assert digest(_commit(repo, {"tools/other.py": "V = 2"}, "unrelated")) == before
    for path in (_HELPER, "tools/__init__.py", "tools/sub/__init__.py"):
        after = digest(_commit(repo, {path: "VAL = 2\n"}, "change dependency"))
        assert after != before
        before = after


def test_namespace_and_module_shadowing_are_guarded_in_original_inputs(tmp_path):
    _init_repo(tmp_path)
    sha = _commit(tmp_path, {
        _TEST: "import client",
        _SOURCE: "import tools.sub.helper",
        _HELPER: "VAL = 1",
    }, "namespace")
    paths = _fast(tmp_path, sha, _TEST).input_paths
    assert "tools" not in paths
    assert {_HELPER, "tools/__init__.py", "tools/sub/__init__.py", "tools/sub/helper/__init__.py"} <= set(paths)
    new = _commit(tmp_path, {"tools/sub/__init__.py": _DYNAMIC}, "add package")
    assert "tools" in _fast(tmp_path, new, _TEST).input_paths


def test_failed_extra_read_falls_back_and_retries(tmp_path, monkeypatch):
    sha = _workspace(tmp_path)
    read = cache._batch_read_git_blobs

    def fail_extra(repo, commit, paths):
        return {} if _HELPER in paths else read(repo, commit, paths)

    with monkeypatch.context() as patch:
        patch.setattr(cache, "_batch_read_git_blobs", fail_extra)
        assert "tools" in _fast(tmp_path, sha, _TEST).input_paths
    paths = _fast(tmp_path, sha, _TEST).input_paths
    assert _HELPER in paths and "tools" not in paths


@pytest.mark.parametrize("helper", [
    _DYNAMIC, "import tools", "from tools import UNKNOWN", "import tools.missing",
    "from .missing import value", "bad syntax!",
])
def test_ambiguous_reached_extra_widens_to_whole_tree(tmp_path, helper):
    sha = _workspace(tmp_path, helper=helper)
    paths = _fast(tmp_path, sha, _TEST).input_paths
    assert {"tools", "packages/unrelated/src", "tests"} <= set(paths)


@pytest.mark.parametrize("from_test", [True, False])
def test_bare_import_is_not_hidden_by_a_specific_import(tmp_path, from_test):
    sha = _workspace(tmp_path, "import tools\nfrom tools.sub.helper import VAL", from_test=from_test)
    assert "tools" in _fast(tmp_path, sha, _TEST).input_paths


@pytest.mark.parametrize(("sizes", "parallel"), [
    ((1,), False), ((40959,), False), ((1, 2, 3), False),
    ((1, 2, 3, 4), True), ((40960,), True), ((20000, 20960), True),
])
def test_targeted_pg_workers_use_combined_blob_sizes(tmp_path, sizes, parallel):
    _init_repo(tmp_path)
    files = {f"tests/integration/test_{i}.py": "#" * size for i, size in enumerate(sizes)}
    sha = _commit(tmp_path, files, "integration")
    prefix = ["pytest", "-n", "2", "--maxschedchunk", "7", "-q"]
    spec = _make_spec(tmp_path, {"pytest_integration_argv": prefix})
    provider = PythonMonorepoVerifyProvider()
    for mode in ("targeted", "full"):
        plan = provider.build_run_spec(
            spec, aggregate_key="task:workers", commit_sha=sha, changed_files=tuple(files), mode=mode,
        )
        argv = next(cmd.argv for cmd in plan.commands if cmd.name == "integration")
        expected = prefix if parallel or mode == "full" else ["pytest", "-q"]
        assert list(argv[:len(expected)]) == expected
        if mode == "targeted":
            assert set(argv[len(expected):]) == set(files)


def test_pg_workers_tuned_after_non_pg_split(tmp_path):
    _init_repo(tmp_path)
    pg = "tests/integration/test_real_pg.py"
    files = {pg: "import psycopg", **{f"tests/integration/test_pure_{i}.py": "" for i in range(3)}}
    sha = _commit(tmp_path, files, "split")
    spec = _make_spec(tmp_path, {
        "split_non_pg_integration": True,
        "pytest_integration_argv": ["pytest", "-n2", "--maxschedchunk=5", "-q"],
    })
    plan = PythonMonorepoVerifyProvider().build_run_spec(
        spec, aggregate_key="task:split", commit_sha=sha, changed_files=tuple(files),
    )
    commands = {cmd.name: cmd for cmd in plan.commands}
    assert "integration-nopg" in commands
    assert list(commands["integration"].argv) == ["pytest", "-q", pg]
