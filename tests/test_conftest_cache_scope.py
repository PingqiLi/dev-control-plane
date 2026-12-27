"""Targeted lane inputs from pytest fixtures and bounded helper traversal."""

from functools import partial

import pytest

from dcp.plugins import python_monorepo_cache as cache
from dcp.plugins.python_test_inputs import analyze_test_cache_inputs
from test_python_monorepo_precision import _bare, _fast

_TEST = "tests/unit/test_case.py"
_ROOT = "tests/conftest.py"
_CHILD = "tests/unit/conftest.py"
_MEMBERS = {
    "packages/needed/src/needed.py": "",
    "packages/unused/src/unused.py": "",
}
_FIXTURES = """import pytest

@pytest.fixture(name="resource")
def provide():
    import needed

@pytest.fixture
def spare():
    import unused
"""


def test_unrequested_fixture_skips_lazy_import_but_keeps_conftest(tmp_path):
    repo, sha = _bare(tmp_path, {
        **_MEMBERS, _TEST: "def test_case(): pass", _ROOT: _FIXTURES,
    })
    analysis = analyze_test_cache_inputs(repo, sha, [_TEST], require_complete=True)
    assert _ROOT in analysis.test_files
    assert analysis.truncated_dirs == ()
    paths = _fast(repo, sha, _TEST).input_paths
    assert _ROOT in paths
    assert not set(paths).intersection({"packages/needed/src", "packages/unused/src"})
    selected = analyze_test_cache_inputs(repo, sha, [_ROOT], require_complete=True)
    assert {"needed", "unused"} <= selected.imported_modules


def test_dynamic_import_only_widens_inputs_when_fixture_is_active(tmp_path):
    other = "tests/unit/test_other.py"
    repo, sha = _bare(tmp_path, {
        **_MEMBERS,
        _TEST: "def test_case(): pass",
        other: "def test_other(loader): pass",
        _ROOT: "import pytest\n@pytest.fixture\ndef loader(): return __import__(name)",
    })
    narrow = _fast(repo, sha, _TEST).input_paths
    assert _ROOT in narrow and "packages/unused/src" not in narrow
    wide = _fast(repo, sha, other).input_paths
    assert {"tests", "packages/unused/src", "packages/needed/src"} <= set(wide)


@pytest.mark.parametrize("test", [
    "async def test_case(*, resource): pass",
    "@pytest.mark.usefixtures('resource')\ndef test_case(): pass",
    "pytestmark = [pytest.mark.usefixtures('resource')]",
    "class TestCase:\n    pytestmark = pytest.mark.usefixtures('resource')",
    "def test_case(request): request.getfixturevalue('resource')",
    "from tests.conftest import provide as factory",
])
def test_literal_fixture_requests_and_direct_imports(tmp_path, test):
    repo, sha = _bare(tmp_path, {**_MEMBERS, _TEST: "import pytest\n" + test, _ROOT: _FIXTURES})
    paths = _fast(repo, sha, _TEST).input_paths
    assert "packages/needed/src" in paths
    assert "packages/unused/src" not in paths


def test_late_helper_activates_nested_fixture_chain_and_referenced_class(tmp_path):
    repo, sha = _bare(tmp_path, {
        **_MEMBERS,
        _TEST: "import tests.support",
        "tests/support.py": "from pytest import fixture\n@fixture\ndef local(child): pass",
        _CHILD: "import pytest\n@pytest.fixture\ndef child(parent): pass",
        _ROOT: _FIXTURES + """
@pytest.fixture
def parent(request):
    return build(request.getfixturevalue('resource'))

def build(value):
    return Factory.create(value)

class Factory:
    @staticmethod
    def create(value):
        import indirect

def unrelated():
    import unused
""",
        "packages/indirect/src/indirect.py": "",
    })
    paths = _fast(repo, sha, _TEST).input_paths
    assert {_ROOT, _CHILD, "packages/needed/src", "packages/indirect/src"} <= set(paths)
    assert "packages/unused/src" not in paths


@pytest.mark.parametrize("statement", [
    "import needed",
    "def load(): import needed\nload()",
    "def pytest_configure(config): import needed",
    "@pytest.fixture(autouse=True)\ndef setup(): import needed",
    "@pytest.fixture(autouse=flag)\ndef setup(): import needed",
    "@pytest.fixture(name=alias)\ndef setup(): import needed",
    "@pytest.fixture(autouse=True)\n@pytest.mark.usefixtures('resource')\ndef setup(): pass",
])
def test_always_active_conftest_code(tmp_path, statement):
    repo, sha = _bare(tmp_path, {
        **_MEMBERS, _TEST: "def test_case(): pass", _ROOT: _FIXTURES + statement,
    })
    paths = _fast(repo, sha, _TEST).input_paths
    assert "packages/needed/src" in paths
    assert "packages/unused/src" not in paths


@pytest.mark.parametrize(("path", "statement"), [
    (_TEST, "def test_case(request): request.getfixturevalue(var)"),
    (_TEST, "pytestmark = pytest.mark.usefixtures(var)"),
    (_TEST, "from tests.conftest import *"),
    (_TEST, "import tests.conftest as config"),
    ("tests/support.py", "request.getfixturevalue(var)"),
    (_CHILD, "def deferred(): request.getfixturevalue(var)"),
    (_ROOT, "exec(source)"),
    (_ROOT, "eval(source)"),
    (_ROOT, "pytest_plugins = get_plugins()"),
])
def test_ambiguous_requests_keep_whole_conftest(tmp_path, path, statement):
    files = {
        **_MEMBERS, _TEST: "import tests.support\n", "tests/support.py": "",
        _CHILD: "", _ROOT: _FIXTURES,
    }
    files[path] += statement
    repo, sha = _bare(tmp_path, files)
    paths = _fast(repo, sha, _TEST).input_paths
    assert {"packages/needed/src", "packages/unused/src"} <= set(paths)


@pytest.mark.parametrize("limit", [{"max_depth": 0}, {"max_files": 2}])
def test_truncated_helper_directory_scans_source_closure(tmp_path, monkeypatch, limit):
    repo, sha = _bare(tmp_path, {
        **_MEMBERS,
        _TEST: "from tests.support import first, second",
        _ROOT: "import pytest\n@pytest.fixture\ndef entry(): import indirect",
        "tests/support/first.py": "import needed",
        "tests/support/second.py": "def test_other(entry): pass",
        "packages/needed/src/dep.py": "import transitive",
        "packages/transitive/src/transitive.py": "",
        "packages/indirect/src/indirect.py": "",
    })
    bounded = partial(analyze_test_cache_inputs, **limit)
    assert bounded(repo, sha, [_TEST], require_complete=True) is None
    analysis = bounded(repo, sha, [_TEST], require_complete=True, allow_dynamic_fallback=True)
    assert analysis.truncated_dirs == ("tests/support",)
    assert _CHILD in analysis.test_files
    monkeypatch.setattr(cache, "analyze_test_cache_inputs", bounded)
    paths = _fast(repo, sha, _TEST).input_paths
    assert {
        "tests/support", "packages/needed/src", "packages/transitive/src", "packages/indirect/src",
    } <= set(paths)
    assert "packages/unused/src" not in paths


@pytest.mark.parametrize(("source", "valid"), [
    ("importlib.import_module(name)", True),
    ("import needed\ninvalid !", False),
])
def test_truncated_scan_widens_dynamic_imports_or_rejects_errors(tmp_path, monkeypatch, source, valid):
    repo, sha = _bare(tmp_path, {
        **_MEMBERS, _TEST: "import tests.support.helper", "tests/support/helper.py": source,
    })
    bounded = partial(analyze_test_cache_inputs, max_depth=0)
    monkeypatch.setattr(cache, "analyze_test_cache_inputs", bounded)
    paths = _fast(repo, sha, _TEST).input_paths
    if not valid:
        assert paths == ()
    else:
        assert {"tests", "packages/unused/src", "packages/needed/src"} <= set(paths)


def test_root_file_truncation_and_missing_selected_file(tmp_path):
    repo, sha = _bare(tmp_path, {_TEST: "", "conftest.py": "import needed"})
    bounded = partial(
        analyze_test_cache_inputs, require_complete=True, allow_dynamic_fallback=True, max_files=1,
    )
    assert bounded(repo, sha, [_TEST]).truncated_dirs == ("conftest.py",)
    assert bounded(repo, sha, [_TEST, "tests/missing.py"]) is None


@pytest.mark.parametrize("source", ["invalid !", "from .missing import name"])
def test_invalid_ancestor_disables_cache_despite_pending_helpers(tmp_path, source):
    repo, sha = _bare(tmp_path, {
        _TEST: "import tests.support", _ROOT: source, "tests/support.py": "",
    })
    assert analyze_test_cache_inputs(
        repo, sha, [_TEST], require_complete=True, allow_dynamic_fallback=True, max_depth=0,
    ) is None
