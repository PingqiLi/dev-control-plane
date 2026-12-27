"""Architectural boundary guard & plugin decoupling contract tests.

Enforces that DCP core packages (`core`, `pipeline`, `executors`, `providers`, `server`, `cli`)
and UI assets stay 100% project-agnostic and domain-neutral, that optional project adapters are
decoupled via `dcp.plugins` entry points, and that `generic.v1` provides first-class composable
verification, review, and merge capabilities.
"""

from __future__ import annotations

import ast
import subprocess
import tomllib
from pathlib import Path

import pytest

import dcp.plugins as plugins_pkg
from dcp.core.contracts import CheckCommand, ServiceSpec
from dcp.core.errors import ValidationError
from dcp.core.projects import ProjectSpec
from dcp.plugins import (
    AcceptanceVerifier,
    AlembicMergePolicy,
    MergePolicy,
    PythonMonorepoVerifyProvider,
    ReviewGate,
    StrictSingleGenReviewGate,
    VerifyProvider,
    WakeNotifier,
    build_generic_plugin,
    default_registry,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src" / "dcp"
PROTECTED_PACKAGES = ("core", "pipeline", "executors", "providers", "server", "cli", "harnesses")
GENERIC_PLUGIN_MODULES = (
    "protocol.py",
    "generic.py",
    "alembic_migration.py",
    "strict_review.py",
    "python_monorepo.py",
)

FORBIDDEN_DOMAIN_TERMS_CI: tuple[str, ...] = (
    "pre_live_soak",
    "实盘",
    "scope:pre-live",
    "post-promotion",
    "post-go-live",
    "post_go_live",
    "go-live",
    "投产后",
    "roadmap:parked",
)

FORBIDDEN_TOOLCHAIN_LITERALS: tuple[str, ...] = (
    "alembic/versions/",
    "alembic.ini",
    "migration-chain:",
    "layer:",
)

HEAD_SHA = "a" * 40


def _iter_core_source_files() -> list[Path]:
    files: list[Path] = []
    for pkg in PROTECTED_PACKAGES:
        pkg_dir = SRC_ROOT / pkg
        assert pkg_dir.is_dir(), f"missing package dir {pkg_dir}"
        for pattern in ("*.py", "*.css", "*.js"):
            files.extend(pkg_dir.rglob(pattern))
    return sorted(set(files))


def test_public_distribution_has_no_private_or_retired_identifiers():
    import re

    home_rx = re.compile(rb"/(?:users|home)/", re.I)
    key_rx = re.compile(rb"-----begin (?:[a-z0-9]+ )*private key-----", re.I)
    retired_route_rx = re.compile(rb"/v\[12\]/", re.I)
    paths = [p for p in REPO_ROOT.iterdir() if p.is_file() and p.name != ".git"]
    for directory in ("src", "scripts", "examples", "docs"):
        paths.extend(p for p in (REPO_ROOT / directory).rglob("*")
                     if p.is_file() and "__pycache__" not in p.parts and p.suffix not in (".pyc", ".png"))
    violations = []
    for path in paths:
        relative = path.relative_to(REPO_ROOT)
        rel_bytes = ("/" + str(relative)).encode()
        content = path.read_bytes()
        if home_rx.search(rel_bytes) or home_rx.search(content):
            violations.append((str(relative), "machine-local-home-path"))
        if key_rx.search(content):
            violations.append((str(relative), "private-key-header"))
        if retired_route_rx.search(content):
            violations.append((str(relative), "retired-version-route-regex"))
    assert not violations, violations


def _domain_violations(source: str, *, python: bool) -> list[tuple[int, str]]:
    strings = (
        ((n.lineno, n.value) for n in ast.walk(ast.parse(source))
         if isinstance(n, ast.Constant) and isinstance(n.value, str))
        if python else enumerate(source.splitlines(), 1)
    )
    terms = (*FORBIDDEN_DOMAIN_TERMS_CI, *FORBIDDEN_TOOLCHAIN_LITERALS)
    return [(line, term) for line, value in strings for term in terms if term in value.casefold()]


@pytest.mark.parametrize("expr", ['("domain:", "layer:")', '["a", "layer:"]', '{"a", "layer:"}',
                                  '{"key": ["LAYER:"]}', 'f"layer:{name}"'])
def test_ast_detects_nested_domain_labels(expr):
    assert _domain_violations(expr, python=True) == [(1, "layer:")]


def test_core_packages_and_ui_assets_have_zero_implicit_domain_leaks() -> None:
    """Prevent implicit domain terminology, label conventions, and Alembic/layer hardcoding in core."""
    violations: list[str] = []
    scanned = _iter_core_source_files()
    assert any(p.suffix == ".css" for p in scanned), "expected UI CSS assets in protected scan"
    assert any(p.suffix == ".js" for p in scanned), "expected UI JS assets in protected scan"

    for src_file in scanned:
        rel = src_file.relative_to(SRC_ROOT)
        source = src_file.read_text(encoding="utf-8")
        hits = set(_domain_violations(source, python=False))
        if src_file.suffix == ".py":
            hits.update(_domain_violations(source, python=True))
        for line, term in sorted(hits):
            violations.append(f"{rel}:{line}: forbidden domain convention {term!r}")

    assert violations == [], "Implicit domain/toolchain leak violations:\n" + "\n".join(violations)




def _imports(path: str):
    """Yield absolute module and symbol names, including imports inside functions."""
    from importlib.util import resolve_name

    module = "dcp." + path.removesuffix(".py").replace("/", ".")
    package = module.rpartition(".")[0]
    for node in ast.walk(ast.parse((SRC_ROOT / path).read_text())):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, ""
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                yield base, alias.name


def test_projects_and_resources_imports_are_acyclic():
    def imports_module(source, target):
        return any(target in (base, f"{base}.{name}") for base, name in _imports(source))

    assert not (imports_module("core/projects.py", "dcp.core.resources")
                and imports_module("core/resources.py", "dcp.core.projects"))


def test_coord_relay_uses_public_workspace_guard_helpers():
    for module, name in _imports("cli/coord_relay.py"):
        if module == "dcp.cli.workspace_guard":
            assert not name.startswith("_"), name


def test_protected_packages_only_import_plugin_registry_or_protocol() -> None:
    allowed_registry_symbols = {
        "AcceptanceVerifier",
        "MergePolicy",
        "PluginRegistry",
        "ProjectPlugin",
        "ReviewGate",
        "VerifyProvider",
        "WakeNotifier",
        "default_registry",
    }
    violations: list[str] = []
    for src_file in _iter_core_source_files():
        if src_file.suffix != ".py":
            continue
        rel = src_file.relative_to(SRC_ROOT).as_posix()
        for base, name in _imports(rel):
            if base == "dcp.plugins.protocol":
                continue
            if base == "dcp.plugins":
                if not name or name not in allowed_registry_symbols:
                    violations.append(f"{rel}: imports non-protocol plugin symbol {base}.{name or '*'}")
            elif base.startswith("dcp.plugins."):
                violations.append(f"{rel}: imports concrete plugin module {base} ({name})")
    assert violations == [], "Protected packages must depend only on dcp.plugins registry/protocol:\n" + "\n".join(violations)


def test_plugin_protocol_helpers_decouple_review_triggers_and_wake_records() -> None:
    from dcp.core.contracts import WakeSignal
    from dcp.plugins.generic import FileInboxWakeNotifier
    from dcp.plugins.protocol import (
        ProjectPlugin,
        collect_plugin_global_triggers,
        gate_requires_live_review,
        resolve_review_mode,
    )

    spec = ProjectSpec("demo", "local", "localhost", "demo", "org/demo", "main", "generic.v1", {})
    strict_gate = StrictSingleGenReviewGate()
    generic_plugin = build_generic_plugin()

    assert resolve_review_mode(spec, strict_gate) == "strict"
    assert resolve_review_mode(spec, generic_plugin.review) == "optional"
    assert gate_requires_live_review(spec, strict_gate) is True
    assert gate_requires_live_review(spec, generic_plugin.review) is False

    optional_spec = ProjectSpec(
        "demo", "local", "localhost", "demo", "org/demo", "main", "generic.v1", {"review": {"mode": "optional"}}
    )
    assert resolve_review_mode(optional_spec, strict_gate) == "optional"
    assert gate_requires_live_review(optional_spec, strict_gate) is True

    class _LenientGate:
        def requires_live_review(self, _spec: ProjectSpec) -> bool:
            return False

    strict_spec = ProjectSpec(
        "demo", "local", "localhost", "demo", "org/demo", "main", "generic.v1", {"review": {"mode": "strict"}}
    )
    assert gate_requires_live_review(strict_spec, _LenientGate()) is True

    alembic_plugin = ProjectPlugin(
        name="alembic.v1",
        verify=generic_plugin.verify,
        review=generic_plugin.review,
        merge=AlembicMergePolicy(default_migration_prefixes=("alembic/versions/",)),
        wake=generic_plugin.wake,
    )
    assert {"alembic.ini", "alembic", "alembic/versions/"} <= set(collect_plugin_global_triggers(alembic_plugin, spec))
    assert "alembic.ini" not in collect_plugin_global_triggers(generic_plugin, spec)

    signal = WakeSignal("demo", "d-1", "task:T-1", "owner", "landed", HEAD_SHA, {"ok": True})
    rec = FileInboxWakeNotifier.build_record(signal)
    assert rec["delivery_id"] == "d-1" and rec["delivered_at"] > 0


def test_pyproject_declares_no_bundled_entry_points_and_exports_generic_policies() -> None:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["project"]["dependencies"] == []
    ep_group = data.get("project", {}).get("entry-points", {}).get("dcp.plugins", {})
    assert ep_group == {}

    # Generic reusable policies and 5 protocol slots are exported cleanly at top level
    for symbol in (
        AcceptanceVerifier,
        AlembicMergePolicy,
        MergePolicy,
        PythonMonorepoVerifyProvider,
        ReviewGate,
        StrictSingleGenReviewGate,
        VerifyProvider,
        WakeNotifier,
    ):
        assert symbol is not None


def test_default_registry_entry_point_decoupling(monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace
    from types import SimpleNamespace
    from dcp.core.errors import NotFoundError

    base = build_generic_plugin()
    custom = replace(base, name="custom.v1")
    entries = []

    def discover(*, group):
        assert group == "dcp.plugins"
        return entries

    monkeypatch.setattr(plugins_pkg.metadata, "entry_points", discover)
    assert default_registry(load_entry_points=True).list_names() == ["generic.v1"]
    with pytest.raises(NotFoundError, match="custom.v1"):
        default_registry().get("custom.v1")
    entries.append(SimpleNamespace(name=custom.name, load=lambda: lambda: custom))
    registry = default_registry()
    assert registry.list_names() == ["custom.v1", "generic.v1"]
    assert registry.get("custom.v1") is custom
    for slot in ("verify", "review", "merge", "wake", "acceptance"):
        assert getattr(custom, slot) is getattr(base, slot)
    entries.append(entries[0])
    with pytest.raises(ValidationError, match="duplicate.*custom.v1"):
        default_registry()


def test_registered_plugins_implement_full_merge_policy_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    reg = default_registry(load_entry_points=True)

    for adapter_name in reg.list_names():
        plugin = reg.get(adapter_name)
        assert callable(getattr(plugin.merge, "plan_merge", None))
        assert callable(getattr(plugin.merge, "resolve_lock_key", None))
        assert callable(getattr(plugin.merge, "validate_merged_commit", None))

        spec = ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter=adapter_name,
            config={},
        )
        serialized, lock_key = plugin.merge.resolve_lock_key(
            spec,
            target_branch="main",
            changed_files=("README.md",),
        )
        assert serialized is False
        assert lock_key == "branch:main"
        # Non-migration commit validates cleanly without raising
        plugin.merge.validate_merged_commit(
            spec,
            merged_commit_sha=HEAD_SHA,
            changed_files=("README.md",),
        )


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def test_generic_plugin_supports_python_monorepo_strategy(tmp_path: Path) -> None:
    bare = tmp_path / "mono.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "DCP Test")

    files = {
        "pyproject.toml": "[project]\nname = 'demo-mono'\nversion = '0.1.0'\n",
        "src/demo/__init__.py": "",
        "src/demo/billing.py": "def total(x: int) -> int:\n    return x * 2\n",
        "tests/unit/test_billing.py": "from demo.billing import total\n\ndef test_total():\n    assert total(2) == 4\n",
        "tests/integration/test_billing_pg.py": "from demo.billing import total\n\ndef test_pg():\n    assert total(3) == 6\n",
    }
    for rel, content in files.items():
        dst = work / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "seed monorepo")
    _git(work, "push", "origin", "main")
    sha = _git(work, "rev-parse", "HEAD")

    spec = ProjectSpec(
        project_id="mono",
        provider="local",
        host="localhost",
        repository_id="mono",
        repository_slug="org/mono",
        default_branch="main",
        adapter="generic.v1",
        config={
            "verify": {
                "strategy": "python_monorepo",
                "executor": "local_sandbox",
                "repo_path": str(bare),
            }
        },
    )
    plugin = default_registry(load_entry_points=False).get("generic.v1")
    targeted = plugin.verify.build_run_spec(
        spec,
        aggregate_key="task:1",
        commit_sha=sha,
        changed_files=("src/demo/billing.py",),
        source_repo_path=str(bare),
        mode="targeted",
    )
    cmd_map = {c.name: c for c in targeted.commands}
    assert "fast" in cmd_map
    assert "tests/unit/test_billing.py" in cmd_map["fast"].argv
    assert "integration" in cmd_map
    assert "tests/integration/test_billing_pg.py" in cmd_map["integration"].argv
    assert cmd_map["integration"].needs_postgres is True

    full = plugin.verify.build_run_spec(
        spec,
        aggregate_key="task:1",
        commit_sha=sha,
        changed_files=("src/demo/billing.py",),
        source_repo_path=str(bare),
        mode="full",
    )
    full_names = {c.name for c in full.commands}
    assert {"fast", "integration"}.issubset(full_names)


def test_generic_plugin_forwards_services_tmpfs_size_and_runtime_profile() -> None:
    plugin = default_registry(load_entry_points=False).get("generic.v1")

    spec = ProjectSpec(
        project_id="svc-app",
        provider="local",
        host="localhost",
        repository_id="svc-app",
        repository_slug="org/svc-app",
        default_branch="main",
        adapter="generic.v1",
        config={
            "verify": {
                "executor": "docker_host",
                "tmpfs_size": "2g",
                "runtime_profile": "python",
                "commands": [
                    {
                        "name": "unit",
                        "cmd": ["pytest", "-q"],
                    },
                    {
                        "name": "integration",
                        "cmd": ["pytest", "tests/integration", "-q"],
                        "tmpfs_size": "6g",
                        "runtime_profile": "generic",
                        "services": [
                            {
                                "kind": "postgres",
                                "image": "postgres:16-alpine",
                                "url_env": "APP_DB_URL",
                                "url_scheme": "postgresql+asyncpg",
                                "memory": "1g",
                                "options": {"max_connections": 120},
                            },
                            {"kind": "redis", "url_env": "REDIS_URL"},
                        ],
                    },
                ],
            }
        },
    )

    run_spec = plugin.verify.build_run_spec(
        spec,
        aggregate_key="task:2",
        commit_sha=HEAD_SHA,
        changed_files=("src/app.py",),
    )
    unit_cmd, integ_cmd = run_spec.commands
    assert unit_cmd.services == ()
    assert unit_cmd.tmpfs_size == "2g"
    assert unit_cmd.tmpfs_size == "2g"
    assert unit_cmd.runtime_profile == "python"

    assert integ_cmd.tmpfs_size == "6g"
    assert integ_cmd.runtime_profile == "generic"
    assert integ_cmd.services == (
        ServiceSpec(
            kind="postgres",
            image="postgres:16-alpine",
            url_env="APP_DB_URL",
            url_scheme="postgresql+asyncpg",
            memory="1g",
            options={"max_connections": 120},
        ),
        ServiceSpec(kind="redis", url_env="REDIS_URL"),
    )

    # Legacy command without new fields keeps default values and backward-compatible digest
    legacy_spec = ProjectSpec(
        project_id="legacy-app",
        provider="local",
        host="localhost",
        repository_id="legacy-app",
        repository_slug="org/legacy-app",
        default_branch="main",
        adapter="generic.v1",
        config={
            "verify": {
                "executor": "local_sandbox",
                "commands": [{"name": "unit", "cmd": ["pytest", "-q"]}],
            }
        },
    )
    legacy_cmd = plugin.verify.build_run_spec(
        legacy_spec,
        aggregate_key="task:3",
        commit_sha=HEAD_SHA,
        changed_files=("src/a.py",),
    ).commands[0]
    assert legacy_cmd.services == ()
    assert legacy_cmd.tmpfs_size == "4g"
    assert legacy_cmd.runtime_profile == "auto"
    assert legacy_cmd.cmd_digest == CheckCommand(name="unit", argv=("pytest", "-q")).cmd_digest

    # Validation errors on malformed declarations
    bad_services_spec = ProjectSpec(
        project_id="bad",
        provider="local",
        host="localhost",
        repository_id="bad",
        repository_slug="org/bad",
        default_branch="main",
        adapter="generic.v1",
        config={"verify": {"commands": [{"name": "x", "cmd": ["true"], "services": "postgres"}]}},
    )
    with pytest.raises(ValidationError):
        plugin.verify.build_run_spec(bad_services_spec, aggregate_key="t", commit_sha=HEAD_SHA, changed_files=())

    bad_profile_spec = ProjectSpec(
        project_id="bad2",
        provider="local",
        host="localhost",
        repository_id="bad2",
        repository_slug="org/bad2",
        default_branch="main",
        adapter="generic.v1",
        config={"verify": {"commands": [{"name": "x", "cmd": ["true"], "runtime_profile": "invalid"}]}},
    )
    with pytest.raises(ValidationError):
        plugin.verify.build_run_spec(bad_profile_spec, aggregate_key="t", commit_sha=HEAD_SHA, changed_files=())


def test_example_project_manifests_parse_cleanly() -> None:
    generic_spec = ProjectSpec.from_file(REPO_ROOT / "examples" / "generic-project.toml")
    assert generic_spec.project_id == "my-service"
    assert generic_spec.adapter == "generic.v1"
    run_spec = default_registry(load_entry_points=False).get("generic.v1").verify.build_run_spec(
        generic_spec,
        aggregate_key="task:example",
        commit_sha=HEAD_SHA,
        changed_files=("src/app.py",),
    )
    assert [c.name for c in run_spec.commands] == ["unit", "lint"]


def test_followup_inheritance_uses_project_prefixes_and_non_gate_policy(tmp_path):
    from dcp.core import TaskSpec
    from test_rework_arbitration_ui import _make_app
    from test_server_cli_consolidation_and_review import split

    app = _make_app(tmp_path, config={
        "tasks": {"followup_inherit_label_prefixes": ["layer:"]},
        "goal_catalog": {"inline": {"groups": [{"id": "G", "nodes": [
            {"id": "g1", "weight": 1, "earned": 0, "tasks": ["another"]},
        ]}]}, "non_gate_labels": ["deferred"], "gate_track_label": "scope:ship"},
    })
    labels = ("DeFeRRed", "Layer:client", "domain:web", "scope:ship", "priority:P0")
    app.tasks.add_task("demo", TaskSpec("A", "Task", labels=labels))
    resp = split(app, "A")
    assert resp.status == 200, resp.body
    followup = app.tasks.get("demo", resp.body["followup_task"]["task_id"])
    assert set(followup.context["labels"]) == {"DeFeRRed", "Layer:client", "domain:web", "review:followup", "priority:P2"}
    assert followup.context["consolidation_bucket"].startswith("followup:post:")

def test_harness_package_dependency_direction():
    import sys
    for path in (SRC_ROOT / "harnesses").rglob("*.py"):
        for module, symbol in _imports(str(path.relative_to(SRC_ROOT))):
            assert (module.split(".")[0] in sys.stdlib_module_names
                    or module.startswith(("dcp.core.", "dcp.harnesses."))), (path, module)


_FOUNDATION = {"core", "providers", "harnesses", "plugins", "executors", "pipeline"}
_APPLICATION = _FOUNDATION | {"server", "server.services", "server.ui"}
_ALLOWED_RUNTIME_EDGES = {
    "core": {"core"},
    "harnesses": {"core", "harnesses"},
    "providers": {"core", "providers"},
    "plugins": {"core", "plugins"},
    "executors": {"core", "harnesses", "executors"},
    "pipeline": _FOUNDATION,
    "server.services": _FOUNDATION | {"server.services"},
    "server.ui": _FOUNDATION | {"server.ui"},
    "server.routers": _APPLICATION | {"server.routers"},
    "server": _APPLICATION,
    "cli": _APPLICATION | {"cli"},
}


def _layer(module):
    for layer in ("server.services", "server.ui", "server.routers", *_ALLOWED_RUNTIME_EDGES):
        if module == f"dcp.{layer}" or module.startswith(f"dcp.{layer}."):
            return layer
    return None


def _import_edges(source, package):
    """Resolve relative imports, including 'from .. import routers', and both arms of type guards."""
    from importlib.util import resolve_name
    tree = ast.parse(source)
    typing_names = {a.asname or "typing" for n in ast.walk(tree) if isinstance(n, ast.Import)
                    for a in n.names if a.name == "typing"}
    guards = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
              and n.module == "typing" for a in n.names if a.name == "TYPE_CHECKING"}

    def visit(node, type_only=False):
        if isinstance(node, ast.If):
            test = node.test
            negative = isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not)
            guard = test.operand if negative else test
            if ((isinstance(guard, ast.Name) and guard.id in guards)
                or (isinstance(guard, ast.Attribute) and guard.attr == "TYPE_CHECKING"
                    and isinstance(guard.value, ast.Name) and guard.value.id in typing_names)):
                for stmt in node.body:
                    yield from visit(stmt, type_only or not negative)
                for stmt in node.orelse:
                    yield from visit(stmt, type_only or negative)
                return
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name, type_only
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                yield node.lineno, f"{base}.{alias.name}", type_only
        for child in ast.iter_child_nodes(node):
            yield from visit(child, type_only)

    return list(visit(tree))


def test_layered_runtime_import_matrix():
    import sys
    violations = []
    for path in SRC_ROOT.rglob("*.py"):
        rel = path.relative_to(SRC_ROOT)
        module = "dcp." + ".".join(rel.with_suffix("").parts)
        source_layer = _layer(module)
        if source_layer is None:
            assert rel.as_posix() in {"__init__.py", "__main__.py"}, rel
            allowed = {"core"} if rel.name == "__init__.py" else {"cli"}
        else:
            allowed = _ALLOWED_RUNTIME_EDGES[source_layer]
        for line, target, type_only in _import_edges(path.read_text(), module.rpartition(".")[0]):
            if type_only or target.split(".")[0] in sys.stdlib_module_names:
                continue
            if rel.as_posix() == "server/app.py" and _layer(target) == "server.routers":
                continue
            if target == "dcp.__version__" and source_layer == "cli":
                continue
            if _layer(target) not in allowed:
                violations.append(f"{rel}:{line} imports {target}")
    assert not violations, "\n".join(violations)


def test_matrix_distinguishes_type_and_runtime_reverse_edges():
    edges = _import_edges("from typing import TYPE_CHECKING as TC\n"
                          "if TC:\n from .. import routers\nelse:\n from ..routers import tasks\n"
                          "def late():\n from ..routers import deliver\n", "dcp.server.services")
    assert [(module, only) for _, module, only in edges if module.startswith("dcp.")] == [
        ("dcp.server.routers", True), ("dcp.server.routers.tasks", False), ("dcp.server.routers.deliver", False)
    ]


def _state_writes(source):
    import re
    pattern = re.compile(
        r'\b(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|REPLACE\s+INTO|UPDATE(?:\s+OR\s+\w+)?|DELETE\s+FROM)\s+'
        r'(?:(?:main|temp)\s*\.\s*)?["`\[]?(operations\b|merge_intents\b|tasks\b|\{)', re.I)

    def sql_text(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            return "".join(part.value if isinstance(part, ast.Constant) else "{expr}" for part in node.values)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return (sql_text(node.left) or "{expr}") + (sql_text(node.right) or "{expr}")
        return None

    def visit(node):
        statement = sql_text(node)
        if statement is None:
            for child in ast.iter_child_nodes(node):
                yield from visit(child)
        else:
            for match in pattern.finditer(statement):
                yield node.lineno, "dynamic table" if match[1] == "{" else match[1].lower()

    yield from visit(ast.parse(source))


def test_core_state_write_authorities():
    authorities = {
        "dynamic table": {"core/storage_prune.py", "core/tasks/migration.py", "core/coordination_schema.py"},
        "operations": {"core/engine.py", "core/storage_prune.py"},
        "merge_intents": {"pipeline/merge.py", "server/services/delivery_service.py"},
        "tasks": {"core/tasks/" + f + ".py" for f in
                  ("board", "leases", "migration", "dispatch", "path_reservations", "sync_state")}
                 | {"core/coordination_schema.py"},
    }
    violations = []
    for path in SRC_ROOT.rglob("*.py"):
        rel = path.relative_to(SRC_ROOT).as_posix()
        for line, table in _state_writes(path.read_text()):
            if rel not in authorities[table]:
                violations.append(f"{rel}:{line} writes {table}")
    assert not violations, "\n".join(violations)


def test_state_write_detector_includes_multiline_and_quoted_sql():
    assert list(_state_writes('sql = (\'update OR FAIL main."operations" \'\n "SET state=?")')) == [(1, "operations")]
    assert list(_state_writes('sql = "DELETE  FROM [tasks] WHERE id=?"')) == [(1, "tasks")]
    assert list(_state_writes('sql = "INSERT OR REPLACE INTO merge_intents VALUES (?)"')) == [(1, "merge_intents")]
    assert list(_state_writes('sql = f"UPDATE {table} SET state=?"')) == [(1, "dynamic table")]
    assert list(_state_writes('sql = "DELETE FROM " + "operations"')) == [(1, "operations")]


def test_worker_uses_no_private_application_router_methods():
    paths = [SRC_ROOT / "server" / name for name in ("worker.py", "runner.py", "maintenance.py", "land_recovery.py")]
    paths.extend((SRC_ROOT / "server/services").glob("*.py"))
    paths.extend((SRC_ROOT / "cli").glob("*.py"))
    for path in paths:
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Attribute) or not node.attr.startswith("_"):
                continue
            receiver = node.value
            is_app = (isinstance(receiver, ast.Name) and receiver.id == "app"
                      or isinstance(receiver, ast.Attribute) and receiver.attr == "app")
            assert not is_app, (path.relative_to(SRC_ROOT), node.lineno, node.attr)
