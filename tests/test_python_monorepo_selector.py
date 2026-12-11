"""Tests for the project-agnostic Python monorepo test selector (`dcp.plugins.python_monorepo`)."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

from dcp.core import ProjectSpec
from dcp.executors.workspace import WorkspaceManager
from dcp.plugins.python_monorepo import (
    DEFAULT_MONOREPO_PRESET,
    PythonMonorepoVerifyProvider,
    SelectionPlan,
    _clamp_integration_xdist,
    _maybe_tune_xdist,
    _subsystem_tokens,
    classify_monorepo_changes,
    migration_prefixes,
    resolve_preset,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture(scope="module")
def acme_monorepo(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path | str]:
    """Create a bare Git repo for a fictional `acme-commerce` Python + TS monorepo."""
    root = tmp_path_factory.mktemp("acme-monorepo")
    work = root / "work"
    work.mkdir()
    _git(work, "init", "-b", "main")
    _git(work, "config", "user.email", "ci@acme.example")
    _git(work, "config", "user.name", "Acme CI")

    def snapshot(files: dict[str, str], msg: str) -> str:
        for rel, content in files.items():
            dest = work / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
        _git(work, "add", ".")
        sha = _git(work, "commit-tree", _git(work, "write-tree"), "-m", msg)
        _git(work, "update-ref", "refs/heads/main", sha)
        return sha

    base_files = {
        "pyproject.toml": '[project]\nname = "acme-commerce"\n',
        "uv.lock": "version = 1\n",
        "README.md": "# Acme Commerce\n",
        "tests/conftest.py": "",
        # Shared workspace package
        "packages/billing/pyproject.toml": '[project]\nname = "acme-billing"\n',
        "packages/billing/src/billing/__init__.py": "",
        "packages/billing/src/billing/_tax.py": "def compute_tax(x: int) -> int:\n    return x\n",
        "packages/billing/src/billing/invoice.py": (
            "from billing._tax import compute_tax\n"
            "def total(x: int) -> int:\n    return compute_tax(x)\n"
        ),
        "packages/billing/tests/test_invoice.py": "from billing.invoice import total\n",
        # Domains with dependency edges: fulfillment -> orders -> billing; catalog independent
        "domains/orders/pyproject.toml": (
            '[project]\nname = "acme-orders"\ndependencies = ["acme-billing>=1.0"]\n'
        ),
        "domains/orders/src/orders/__init__.py": "",
        "domains/orders/src/orders/checkout.py": (
            "from billing.invoice import total\n"
            "def checkout(x: int) -> int:\n    return total(x)\n"
        ),
        "domains/orders/tests/test_checkout.py": "from orders.checkout import checkout\n",
        "domains/orders/tests/test_checkout_edge.py": "from orders.checkout import checkout\n",
        "domains/orders/tests/test_checkout_retry.py": "from orders.checkout import checkout\n",
        "domains/orders/tests/integration/test_checkout_pg.py": "import orders.checkout\n",
        "domains/fulfillment/pyproject.toml": (
            '[project]\nname = "acme-fulfillment"\ndependencies = ["acme-orders>=1.0"]\n'
        ),
        "domains/fulfillment/src/fulfillment/__init__.py": "",
        "domains/fulfillment/src/fulfillment/dispatch.py": "import orders.checkout\n",
        "domains/fulfillment/tests/test_dispatch.py": "import fulfillment.dispatch\n",
        "domains/catalog/pyproject.toml": '[project]\nname = "acme-catalog"\n',
        "domains/catalog/src/catalog/__init__.py": "",
        "domains/catalog/src/catalog/sku.py": "SKU_PREFIX = 'ACME'\n",
        "domains/catalog/tests/test_sku.py": "from catalog.sku import SKU_PREFIX\n",
        # Classic src/<pkg>/<subsys> layout (no explicit subsystem_package_prefix)
        "src/acme/shipping/rates.py": "BASE_RATE = 5\n",
        "tests/unit/shipping/test_rates_mirror.py": "def test_mirror(): assert True\n",
        # Schema / migration tests
        "db/migrations/001_init.py": "revision = '001'\ndown_revision = None\n",
        "tests/unit/test_schema_contract.py": "def test_schema(): assert True\n",
        # Custom governance suite
        "tests/governance/test_fast_guard.py": "def test_fast(): assert True\n",
        "tests/governance/test_slow_guard.py": "def test_slow(): assert True\n",
        # Frontend app under apps/web
        "apps/web/package.json": '{"name": "acme-web"}\n',
        "apps/web/src/App.tsx": "export const App = () => null;\n",
        "apps/web/src/components/Cart.tsx": "export const Cart = () => null;\n",
        "apps/web/src/components/Cart.test.tsx": "test('cart', () => {});\n",
    }

    base = snapshot(base_files, "base")
    _git(work, "tag", "base", base)
    orders_edit = snapshot({"domains/orders/src/orders/checkout.py": "from billing.invoice import total\n# v2\n"}, "orders")
    _git(work, "tag", "orders-edit", orders_edit)
    catalog_edit = snapshot({"domains/catalog/src/catalog/sku.py": "SKU_PREFIX = 'ACME-2'\n"}, "catalog")
    _git(work, "tag", "catalog-edit", catalog_edit)
    billing_edit = snapshot({"packages/billing/src/billing/invoice.py": "from billing._tax import compute_tax\n# v2\n"}, "billing")
    _git(work, "tag", "billing-edit", billing_edit)

    bare = root / "acme.git"
    _git(root, "clone", "--bare", str(work), str(bare))
    return {
        "repo": bare,
        "base": base,
        "orders_edit": orders_edit,
        "catalog_edit": catalog_edit,
        "billing_edit": billing_edit,
    }


def _acme_spec(repo: Path, verify: dict | None = None, merge: dict | None = None) -> ProjectSpec:
    cfg: dict = {"verify": {"repo_path": str(repo), **(verify or {})}}
    if merge is not None:
        cfg["merge"] = merge
    return ProjectSpec(
        project_id="acme",
        provider="local",
        host="local",
        repository_id="1",
        repository_slug="acme/commerce",
        default_branch="main",
        adapter="generic.v1",
        config=cfg,
    )


def test_python_monorepo_module_is_100_percent_project_agnostic() -> None:
    module_path = REPO_ROOT / "src" / "dcp" / "plugins" / "python_monorepo.py"
    text = module_path.read_text(encoding="utf-8")
    lowered = text.lower()
    forbidden = (
        "acme",
        "ui_frontend",
        "ui_backend",
        "schema_ownership",
        "legacy_price",
        "god_file",
        "test_alembic_coverage",
        "reconcile_raw_ddl",
    )
    for token in forbidden:
        assert token not in lowered, f"project-specific token {token!r} leaked into python_monorepo.py"

    tree = ast.parse(text, filename=str(module_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert "acme" not in node.module.lower()

    assert DEFAULT_MONOREPO_PRESET.pg_url_env == "DATABASE_URL"
    assert DEFAULT_MONOREPO_PRESET.pg_url_scheme == "postgresql"
    assert DEFAULT_MONOREPO_PRESET.default_shared_cache_key is None
    assert DEFAULT_MONOREPO_PRESET.default_docker_image is None
    assert DEFAULT_MONOREPO_PRESET.frontend_prefixes == ()
    assert DEFAULT_MONOREPO_PRESET.governance_dir == ""
    assert DEFAULT_MONOREPO_PRESET.migration_prefixes == ()
    assert DEFAULT_MONOREPO_PRESET.legacy_src_roots == ("src",)
    assert DEFAULT_MONOREPO_PRESET.legacy_fast_roots == ("tests/unit", "tests/property")


def test_generic_monorepo_reverse_import_1hop_and_zero_acme_pollution(acme_monorepo: dict) -> None:
    repo = Path(acme_monorepo["repo"])
    sha = str(acme_monorepo["base"])
    prov = PythonMonorepoVerifyProvider()

    # 1. Private helper edit expands 1-hop (`_tax.py` -> `invoice.py`) -> unit tests in billing & orders
    rs = prov.build_run_spec(
        _acme_spec(repo, {"frontend_prefixes": ["apps/web/"]}),
        aggregate_key="pr:1",
        commit_sha=sha,
        changed_files=("packages/billing/src/billing/_tax.py",),
        mode="targeted",
    )
    assert rs.docker_image is None
    assert rs.shared_cache_key is None
    cmds = {c.name: c for c in rs.commands}
    assert set(cmds) == {"fast"}  # No phantom governance lane when governance_dir is unset!
    fast = cmds["fast"]
    assert "packages/billing/tests/test_invoice.py" in fast.argv
    assert "domains/catalog/tests/test_sku.py" not in fast.argv
    # Frontend app dir `apps/web/src` must NOT leak into Python PYTHONPATH
    py_paths = fast.env["PYTHONPATH"].split(":")
    assert "/workspace/packages/billing/src" in py_paths
    assert "/workspace/domains/orders/src" in py_paths
    assert "/workspace/apps/web/src" not in py_paths
    assert "/workspace/apps/ui_backend/src" not in py_paths

    # 2. Domain edit selects both fast and integration lanes with neutral PG defaults & fail_fast staging
    rs_orders = prov.build_run_spec(
        _acme_spec(repo, {"pytest_argv": ["pytest", "-n", "4", "-q"]}),
        aggregate_key="pr:2",
        commit_sha=sha,
        changed_files=("domains/orders/src/orders/checkout.py",),
        mode="targeted",
    )
    order_cmds = {c.name: c for c in rs_orders.commands}
    assert set(order_cmds) == {"fast", "integration"}
    assert order_cmds["fast"].stage == 0
    assert order_cmds["integration"].stage == 1
    assert order_cmds["integration"].needs_postgres is True
    assert order_cmds["integration"].pg_url_env == "DATABASE_URL"
    assert order_cmds["integration"].pg_url_scheme == "postgresql"
    assert "alembic" not in order_cmds["integration"].input_paths
    assert "domains/orders/tests/integration/test_checkout_pg.py" in order_cmds["integration"].argv
    # 3+ fast targets preserve `-n 4`; 1 integration target clamps `-n 4` -> `-n 1`!
    assert "-n" in order_cmds["fast"].argv and order_cmds["fast"].argv[order_cmds["fast"].argv.index("-n") + 1] == "4"
    assert "-n" in order_cmds["integration"].argv and order_cmds["integration"].argv[order_cmds["integration"].argv.index("-n") + 1] == "1"

    # 3. Generic `src/<pkg>/<subsys>` layout automatically discovers subsystem mirror without preset prefix
    assert _subsystem_tokens("src/acme/shipping/rates.py") == ("shipping",)
    rs_ship = prov.build_run_spec(
        _acme_spec(repo),
        aggregate_key="pr:3",
        commit_sha=sha,
        changed_files=("src/acme/shipping/rates.py",),
        mode="targeted",
    )
    ship_cmds = {c.name: c for c in rs_ship.commands}
    assert set(ship_cmds) == {"fast"}
    assert "tests/unit/shipping/test_rates_mirror.py" in ship_cmds["fast"].argv


def test_generic_monorepo_workspace_closure_cache(acme_monorepo: dict, tmp_path: Path) -> None:
    repo = Path(acme_monorepo["repo"])
    base = str(acme_monorepo["base"])
    orders_edit = str(acme_monorepo["orders_edit"])
    catalog_edit = str(acme_monorepo["catalog_edit"])
    billing_edit = str(acme_monorepo["billing_edit"])

    prov = PythonMonorepoVerifyProvider()
    spec = _acme_spec(repo, {"frontend_prefixes": ["apps/web/"]})
    manager = WorkspaceManager(tmp_path / "ws")

    def full_cmds(commit: str) -> dict:
        run = prov.build_run_spec(spec, aggregate_key="full", commit_sha=commit, changed_files=(), mode="full")
        return {c.name: c for c in run.commands}

    def cache_key(cmd, commit: str) -> tuple[str, str]:
        return cmd.cmd_digest, manager.subtree_hash("acme", repo, commit, cmd.input_paths)

    c_base = full_cmds(base)
    c_orders = full_cmds(orders_edit)
    c_catalog = full_cmds(catalog_edit)
    c_billing = full_cmds(billing_edit)

    assert {"fast", "integration", "frontend", "fast-domain-orders", "fast-domain-fulfillment", "fast-domain-catalog"} <= set(c_base)
    assert "governance" not in c_base

    # Dependency closure: fulfillment -> orders; catalog isolated
    assert set(p for p in c_base["fast-domain-fulfillment"].input_paths if p.startswith("domains/")) == {
        "domains/fulfillment",
        "domains/orders",
    }
    assert set(p for p in c_base["fast-domain-catalog"].input_paths if p.startswith("domains/")) == {
        "domains/catalog",
    }

    # Editing orders invalidates orders + fulfillment, keeps catalog cached!
    assert cache_key(c_base["fast-domain-orders"], base) != cache_key(c_orders["fast-domain-orders"], orders_edit)
    assert cache_key(c_base["fast-domain-fulfillment"], base) != cache_key(c_orders["fast-domain-fulfillment"], orders_edit)
    assert cache_key(c_base["fast-domain-catalog"], base) == cache_key(c_orders["fast-domain-catalog"], orders_edit)

    # Editing catalog invalidates catalog, keeps orders & fulfillment cached!
    assert cache_key(c_orders["fast-domain-catalog"], orders_edit) != cache_key(c_catalog["fast-domain-catalog"], catalog_edit)
    assert cache_key(c_orders["fast-domain-orders"], orders_edit) == cache_key(c_catalog["fast-domain-orders"], catalog_edit)
    assert cache_key(c_orders["fast-domain-fulfillment"], orders_edit) == cache_key(c_catalog["fast-domain-fulfillment"], catalog_edit)

    # Editing shared packages/billing invalidates every domain lane!
    for lane in ("fast-domain-orders", "fast-domain-fulfillment", "fast-domain-catalog"):
        assert cache_key(c_catalog[lane], catalog_edit) != cache_key(c_billing[lane], billing_edit)


def test_xdist_tuning_and_integration_clamping() -> None:
    assert _maybe_tune_xdist(["pytest", "-n", "4", "-q"], 1) == ["pytest", "-q"]
    assert _maybe_tune_xdist(["pytest", "-nauto", "-q"], 2) == ["pytest", "-q"]
    assert _maybe_tune_xdist(["pytest", "-n", "4", "-q"], 3) == ["pytest", "-n", "4", "-q"]

    assert _clamp_integration_xdist(["pytest", "-n", "4", "-q"], 1) == ["pytest", "-n", "1", "-q"]
    assert _clamp_integration_xdist(["pytest", "--numprocesses=auto", "-q"], 2) == ["pytest", "-n", "1", "-q"]
    assert _clamp_integration_xdist(["pytest", "-n", "0", "-q"], 1) == ["pytest", "-n", "0", "-q"]
    assert _clamp_integration_xdist(["pytest", "--numprocesses=0", "-q"], 1) == ["pytest", "--numprocesses=0", "-q"]
    assert _clamp_integration_xdist(["pytest", "-n", "4", "-q"], 3) == ["pytest", "-n", "4", "-q"]


def test_declarative_verify_config_overrides_preset_fields(acme_monorepo: dict) -> None:
    repo = Path(acme_monorepo["repo"])
    sha = str(acme_monorepo["base"])
    prov = PythonMonorepoVerifyProvider()

    verify_cfg = {
        "pg_url_env": "ACME_TEST_PG_DSN",
        "pg_url_scheme": "postgresql+psycopg",
        "shared_cache_key": "acme-py312",
        "docker_image": "acme-ci:py312",
        "frontend_prefixes": ["apps/web/"],
        "frontend_shared_prefixes": ["apps/web/src/App.tsx", "apps/web/package.json"],
        "governance_dir": "tests/governance",
        "core_governance_tests": ["tests/governance/test_fast_guard.py"],
        "full_governance_prefixes": ["tests/governance/"],
        "migration_prefixes": ["db/migrations/"],
        "schema_unit_tests": ["tests/unit/test_schema_contract.py"],
    }

    # 1. Custom PG env/scheme, cache key, docker image, and fast core governance
    rs = prov.build_run_spec(
        _acme_spec(repo, verify_cfg),
        aggregate_key="pr:10",
        commit_sha=sha,
        changed_files=("domains/orders/src/orders/checkout.py",),
        mode="targeted",
    )
    assert rs.shared_cache_key == "acme-py312"
    assert rs.docker_image == "acme-ci:py312"
    cmds = {c.name: c for c in rs.commands}
    assert cmds["integration"].pg_url_env == "ACME_TEST_PG_DSN"
    assert cmds["integration"].pg_url_scheme == "postgresql+psycopg"
    assert cmds["governance"].argv[-1] == "tests/governance/test_fast_guard.py"

    # 2. Governance dir edit escalates to full governance_dir
    rs_gov = prov.build_run_spec(
        _acme_spec(repo, verify_cfg),
        aggregate_key="pr:11",
        commit_sha=sha,
        changed_files=("tests/governance/test_slow_guard.py",),
        mode="targeted",
    )
    assert [c.name for c in rs_gov.commands] == ["governance"]
    assert rs_gov.commands[0].argv[-1] == "tests/governance"

    # 3. Frontend isolated vs shared override with auto-derived frontend_cwd="apps/web"
    rs_fe_iso = prov.build_run_spec(
        _acme_spec(repo, verify_cfg),
        aggregate_key="pr:12",
        commit_sha=sha,
        changed_files=("apps/web/src/components/Cart.tsx",),
        mode="targeted",
    )
    fe_iso = {c.name: c for c in rs_fe_iso.commands}["frontend"]
    assert fe_iso.cwd_rel == "apps/web"
    assert fe_iso.argv == ("npx", "vitest", "run", "src/components/Cart.test.tsx")
    assert fe_iso.input_paths == ("apps/web",)

    rs_fe_shared = prov.build_run_spec(
        _acme_spec(repo, verify_cfg),
        aggregate_key="pr:13",
        commit_sha=sha,
        changed_files=("apps/web/src/App.tsx",),
        mode="targeted",
    )
    fe_shared = {c.name: c for c in rs_fe_shared.commands}["frontend"]
    assert fe_shared.cwd_rel == "apps/web"
    assert fe_shared.argv == ("npm", "test", "--", "--run")

    # 4. Migration edit triggers schema_unit_tests & migration reason
    rs_mig = prov.build_run_spec(
        _acme_spec(repo, verify_cfg),
        aggregate_key="pr:14",
        commit_sha=sha,
        changed_files=("db/migrations/001_init.py",),
        mode="targeted",
    )
    assert any("migration:db/migrations/001_init.py" == r for r in rs_mig.reasons)
    mig_cmds = {c.name: c for c in rs_mig.commands}
    assert "tests/unit/test_schema_contract.py" in mig_cmds["fast"].argv

    # 5. merge.migration_prefixes takes precedence over verify.migration_prefixes
    assert migration_prefixes({"verify": {"migration_prefixes": ["db/"]}, "merge": {"migration_prefixes": ["sql/"]}}) == ("sql/",)
    resolved = resolve_preset(
        DEFAULT_MONOREPO_PRESET,
        {"verify": {**verify_cfg, "frontend_cwd": "apps/web/client", "subsystem_package_prefix": "src/acme"}},
    )
    assert resolved.frontend_cwd == "apps/web/client"
    assert resolved.subsystem_package_prefix == ("src", "acme")


def test_generic_monorepo_docs_only_requires_explicit_skip_without_governance(acme_monorepo: dict) -> None:
    repo = Path(acme_monorepo["repo"])
    sha = str(acme_monorepo["base"])
    plan = classify_monorepo_changes(("README.md",))
    assert isinstance(plan, SelectionPlan)
    assert plan.lanes == ()
    assert plan.full_suite is False

    from dcp.core.verify_policy import VerificationSkipped

    with pytest.raises(VerificationSkipped, match="skip_when_unmatched"):
        PythonMonorepoVerifyProvider().build_run_spec(
            _acme_spec(repo, {"skip_when_unmatched": True}),
            aggregate_key="pr:docs",
            commit_sha=sha,
            changed_files=("README.md",),
            mode="targeted",
        )
