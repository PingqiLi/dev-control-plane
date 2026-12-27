"""Comprehensive tests for PIPE-352: disjoint-merge reuse, concurrent integration rechecks,
Docker single-thread BLAS/pycache defaults, python_monorepo integration-nopg & lint lanes,
and warm-worktree incremental bind-access permissions.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

import dcp.executors.workspace as ws_mod
from dcp.core import ContentStore, ProjectSpec, TaskSpec, ValidationError
from dcp.core.contracts import CheckCommand
from dcp.executors.docker_host import DockerHostExecutor
from dcp.executors.workspace import WorkspaceManager
from dcp.plugins import PythonMonorepoVerifyProvider
from dcp.server.services import merge_preview
from test_generic_service_contracts import _extract_env_map
from test_land_fencing import _git, _init_bare_and_work, _push_branch_commit
from test_parallel_merge_preview import _all_runs, candidate, execute
from test_path_scope_option_c import _setup_app


# ---------------------------------------------------------------------------
# AC 1: Disjoint-merge fast reuse (fail-closed) + concurrent finalizer recheck
# ---------------------------------------------------------------------------


def _disjoint_app(
    tmp_path: Path,
    *,
    main_change: dict[str, str],
    commands: list[dict],
    extra_verify: dict | None = None,
    extra_merge: dict | None = None,
):
    bare, work, base = _init_bare_and_work(tmp_path)
    base = _push_branch_commit(
        work,
        base,
        "main",
        {
            "src/a/mod.py": "VAL = 1\n",
            "src/app.py": "APP = 1\n",
            "src/b/other.py": "OTHER = 1\n",
            "docs/readme.md": "hello\n",
            "pyproject.toml": "[project]\nname = 'demo'\nversion = '0.1.0'\n",
        },
        "seed",
    )
    head = _push_branch_commit(work, base, "topic", {"src/a/mod.py": "VAL = 2\n"}, "edit a")
    live = _push_branch_commit(work, base, "main", main_change, "advance main")
    cfg = {
        "verify": {
            "executor": "local_sandbox",
            "repo_path": str(bare),
            "commands": commands,
            **(extra_verify or {}),
        },
        "merge": {
            "strategy": "squash",
            "target_branch": "main",
            "local_only": True,
            **(extra_merge or {}),
        },
    }
    app = _setup_app(tmp_path, bare, extra_cfg=cfg)
    app.tasks.add_task("demo", TaskSpec("T", "Modify a", owned_paths=("src/a/mod.py",)))
    claim = app.tasks.claim_task("demo", "T", owner_thread="dev", harness="codex")
    return app, bare, work, claim, head, live


def test_disjoint_merge_reuses_candidate_verification_without_integration_rerun(tmp_path: Path) -> None:
    app, bare, _, claim, head, live = _disjoint_app(
        tmp_path,
        # `src/app.py` shares prefix "src/a" only without slash boundary — must NOT false-overlap `src/a`!
        main_change={"src/app.py": "APP = 2\n", "docs/readme.md": "updated\n"},
        commands=[
            {
                "name": "lane-a",
                "cmd": [sys.executable, "-c", "import pathlib; assert 'VAL = 2' in pathlib.Path('src/a/mod.py').read_text()"],
                "input_paths": ["src/a"],
            },
            {
                "name": "lane-b",
                "cmd": [sys.executable, "-c", "import pathlib; assert pathlib.Path('src/b/other.py').exists()"],
                "input_paths": ["src/b/other.py"],
            },
        ],
    )
    op = execute(app, claim, head)
    assert op.state == "succeeded", op.error
    proof = op.result["merge_preview"]
    assert proof["basis"] == "disjoint_merge"
    assert proof["base_sha"] == live
    assert proof["reused_from_run_id"] == op.result["decision"]["verification"]["run_id"]
    assert "verified_commit" not in proof
    assert proof["tree_oid"] == _git(bare, "rev-parse", "main^{tree}")
    runs = _all_runs(app)
    assert len(runs) == 1 and runs[0][1] == head


def test_disjoint_merge_fail_closed_on_empty_input_paths(tmp_path: Path) -> None:
    app, bare, _, claim, head, live = _disjoint_app(
        tmp_path,
        main_change={"docs/readme.md": "updated\n"},
        commands=[
            {
                "name": "tracked",
                "cmd": [sys.executable, "-c", "print('ok')"],
                "input_paths": ["src/a"],
            },
            {
                "name": "untracked",
                "cmd": [sys.executable, "-c", "print('ok')"],
                # Empty input_paths -> MUST fail-closed and rerun integration_tree!
            },
        ],
    )
    op = execute(app, claim, head)
    assert op.state == "succeeded", op.error
    proof = op.result["merge_preview"]
    assert proof["basis"] == "integration_tree"
    assert proof["base_sha"] == live
    assert len(_all_runs(app)) == 2
    assert proof["tree_oid"] == _git(bare, "rev-parse", "main^{tree}")


def test_disjoint_merge_fail_closed_on_overlapping_input_paths(tmp_path: Path) -> None:
    app, bare, _, claim, head, live = _disjoint_app(
        tmp_path,
        main_change={"src/a/extra.py": "X = 9\n"},
        commands=[
            {
                "name": "lane-a",
                "cmd": [sys.executable, "-c", "print('ok')"],
                "input_paths": ["src/a"],
            },
        ],
    )
    op = execute(app, claim, head)
    assert op.state == "succeeded", op.error
    proof = op.result["merge_preview"]
    assert proof["basis"] == "integration_tree"
    assert proof["base_sha"] == live
    assert len(_all_runs(app)) == 2


@pytest.mark.parametrize(
    "main_change,extra_verify,extra_merge",
    [
        ({"pyproject.toml": "[project]\nname = 'demo'\nversion = '0.2.0'\n"}, None, None),
        ({"uv.lock": "version = 2\n"}, None, None),
        ({"tests/conftest.py": "# changed\n"}, None, None),
        ({"migrations/env.py": "# mig env\n"}, None, None),
        ({"alembic/env.py": "# mig env\n"}, None, {"validator": "alembic"}),
        ({"api/alembic/env.py": "# nested mig env\n"}, None, {"validator": "alembic"}),
        ({"alembic.ini": "[alembic]\n"}, None, {"validator": "alembic"}),
        ({"api/alembic.ini": "[alembic]\n"}, None, {"validator": "alembic"}),
        ({"custom/global.cfg": "k=v\n"}, {"full_triggers": ["custom/global.cfg"]}, None),
        ({"db_schema/001.sql": "SELECT 1;\n"}, None, {"migration_prefixes": ["db_schema/"]}),
    ],
)
def test_disjoint_merge_fail_closed_on_global_triggers(
    tmp_path: Path,
    main_change: dict[str, str],
    extra_verify: dict | None,
    extra_merge: dict | None,
) -> None:
    app, _, _, claim, head, _ = _disjoint_app(
        tmp_path,
        main_change=main_change,
        commands=[
            {
                "name": "lane-a",
                "cmd": [sys.executable, "-c", "print('ok')"],
                "input_paths": ["src/a"],
            },
        ],
        extra_verify=extra_verify,
        extra_merge=extra_merge,
    )
    op = execute(app, claim, head)
    assert op.state == "succeeded", op.error
    assert op.result["merge_preview"]["basis"] == "integration_tree"
    assert len(_all_runs(app)) == 2


def test_disjoint_merge_fail_closed_on_no_reuse(tmp_path: Path) -> None:
    app, _, _, claim, head, _ = _disjoint_app(
        tmp_path,
        main_change={"docs/readme.md": "updated\n"},
        commands=[
            {
                "name": "lane-a",
                "cmd": [sys.executable, "-c", "print('ok')"],
                "input_paths": ["src/a"],
            },
        ],
    )
    op = execute(app, claim, head, allow_reuse=False)
    assert op.state == "succeeded", op.error
    assert op.result["merge_preview"]["basis"] == "integration_tree"
    assert len(_all_runs(app)) == 2


def test_checked_window_releases_finalizer_turn_for_parallel_rechecks_and_fast_lands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = object()
    app = SimpleNamespace(projects={"p": SimpleNamespace(spec=spec)})
    state = {"main": 0, "next": 0}
    recheck_barrier = threading.Barrier(2, timeout=5.0)
    fast_landed = threading.Event()
    recheck_calls: list[tuple[str, int]] = []
    merge_order: list[str] = []

    def fake_preview(app, spec, op, pr, observations, **kwargs):
        branch = op.payload["target_branch"]
        observations["merge_preview"] = {
            "base_sha": f"base-{branch}-{state[branch]}",
            "commit_sha": op.payload["commit_sha"],
            "tree_oid": f"tree-{op.payload['task_id']}-{state[branch]}",
            "candidate_tree_oid": f"cand-{op.payload['task_id']}",
        }
        return None

    def fake_fast_proof(app, spec, plugin, op, proof, skip_ci):
        if skip_ci:
            proof["basis"] = "authorized_skip_ci"
            return True
        return False

    def fake_recheck(app, spec, plugin, op, cancel, proof):
        tid = op.payload["task_id"]
        branch = op.payload["target_branch"]
        recheck_calls.append((tid, state[branch]))
        if tid in ("slow-1", "slow-2") and len([t for t, _ in recheck_calls if t == tid]) == 1:
            # Independent targets run rechecks concurrently — proves `_finalizer_turn` was released!
            recheck_barrier.wait()
            # Wait for the fast-path worker on `main` to cut ahead and merge while slow rechecks run!
            assert fast_landed.wait(timeout=5.0), "fast worker was blocked behind slow rechecks!"
        proof["basis"] = "integration_tree"
        return None

    def fake_base(app, spec, payload, pr, repo, branch):
        return f"base-{branch}-{state[branch]}"

    monkeypatch.setattr(merge_preview, "preview", fake_preview)
    monkeypatch.setattr(merge_preview, "_try_fast_proof", fake_fast_proof)
    monkeypatch.setattr(merge_preview, "_run_integration_check", fake_recheck)
    monkeypatch.setattr(merge_preview, "_base", fake_base)

    def run_worker(task_id: str, *, branch: str = "main", skip_ci: bool = False):
        op = SimpleNamespace(
            project_id="p",
            payload={"task_id": task_id, "commit_sha": f"head-{task_id}", "target_branch": branch},
        )
        ci = SimpleNamespace(github_pr=False, use_skip_ci=skip_ci)
        with merge_preview.checked_window(
            app, spec, None, op, threading.Event(), {}, lambda *a: nullcontext(), branch, None, "squash", ci
        ) as stop:
            assert stop is None, stop
            state[branch] += 1
            merge_order.append(task_id)
            if skip_ci:
                fast_landed.set()
        return task_id

    with ThreadPoolExecutor(max_workers=3) as pool:
        f1 = pool.submit(run_worker, "slow-1", branch="main")
        f2 = pool.submit(run_worker, "slow-2", branch="next")
        f_fast = pool.submit(run_worker, "fast-skip", branch="main", skip_ci=True)
        assert f_fast.result(timeout=5) == "fast-skip"
        assert f1.result(timeout=5) == "slow-1"
        assert f2.result(timeout=5) == "slow-2"

    assert merge_order[0] == "fast-skip"
    assert set(merge_order[1:]) == {"slow-1", "slow-2"}
    # `slow-1` retried cleanly after `fast-skip` advanced `main`; `slow-2` landed on `next` in one pass
    assert sum(1 for t, _ in recheck_calls if t == "slow-1") >= 2
    assert sum(1 for t, _ in recheck_calls if t == "slow-2") == 1
    assert ("p", "main") not in merge_preview._finalizers
    assert ("p", "next") not in merge_preview._finalizers
    assert ("p", "main") not in merge_preview._rechecks
    assert ("p", "next") not in merge_preview._rechecks


# ---------------------------------------------------------------------------
# AC 2: Docker single-thread BLAS/OMP & PYTHONPYCACHEPREFIX
# ---------------------------------------------------------------------------


def test_docker_python_profile_blas_and_pycache_overrides(tmp_path: Path) -> None:
    ws = WorkspaceManager(tmp_path / "ws")
    cas = ContentStore(tmp_path / "cas")
    ex = DockerHostExecutor(ws, cas)

    # 1. Default python profile: single-thread BLAS + PYTHONPYCACHEPREFIX (no PYTHONDONTWRITEBYTECODE)
    default_cmd = CheckCommand(name="py", argv=("pytest", "-q"))
    argv = ex.build_docker_argv(
        image="python:3.12-slim",
        source_dir=tmp_path,
        shared_cache_dir=None,
        cmd=default_cmd,
        container_name="dcp-py-def",
        run_id="vr-1",
    )
    env = _extract_env_map(argv)
    assert env["PYTHONPYCACHEPREFIX"] == "/dcp-pytest-tmp/pycache"
    assert "PYTHONDONTWRITEBYTECODE" not in env
    for key in (
        "OPENBLAS_NUM_THREADS",
        "OMP_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
        "VECLIB_MAXIMUM_THREADS",
    ):
        assert env[key] == "1"

    # 2. Caller overrides specific BLAS threads and explicit PYTHONDONTWRITEBYTECODE opt-out
    opt_out_cmd = CheckCommand(
        name="py-optout",
        argv=("pytest", "-q"),
        env={
            "OMP_NUM_THREADS": "4",
            "OPENBLAS_NUM_THREADS": "2",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    )
    argv2 = ex.build_docker_argv(
        image="python:3.12-slim",
        source_dir=tmp_path,
        shared_cache_dir=None,
        cmd=opt_out_cmd,
        container_name="dcp-py-opt",
        run_id="vr-2",
    )
    env2 = _extract_env_map(argv2)
    assert env2["OMP_NUM_THREADS"] == "4"
    assert env2["OPENBLAS_NUM_THREADS"] == "2"
    assert env2["MKL_NUM_THREADS"] == "1"
    assert env2["NUMEXPR_NUM_THREADS"] == "1"
    assert env2["VECLIB_MAXIMUM_THREADS"] == "1"
    assert env2["PYTHONDONTWRITEBYTECODE"] == "1"
    assert "PYTHONPYCACHEPREFIX" not in env2
    # No duplicate -e flags for overridden keys
    omp_flags = [argv2[i + 1] for i in range(len(argv2) - 1) if argv2[i] == "-e" and argv2[i + 1].startswith("OMP_NUM_THREADS=")]
    assert omp_flags == ["OMP_NUM_THREADS=4"]

    # 3. Caller overrides PYTHONPYCACHEPREFIX explicitly
    custom_pyc = CheckCommand(
        name="py-custom-pyc",
        argv=("pytest", "-q"),
        env={"PYTHONPYCACHEPREFIX": "/dcp-pytest-tmp/custom-pyc"},
    )
    argv3 = ex.build_docker_argv(
        image="python:3.12-slim",
        source_dir=tmp_path,
        shared_cache_dir=None,
        cmd=custom_pyc,
        container_name="dcp-py-pyc",
        run_id="vr-3",
    )
    env3 = _extract_env_map(argv3)
    assert env3["PYTHONPYCACHEPREFIX"] == "/dcp-pytest-tmp/custom-pyc"
    assert "PYTHONDONTWRITEBYTECODE" not in env3
    pyc_flags = [argv3[i + 1] for i in range(len(argv3) - 1) if argv3[i] == "-e" and argv3[i + 1].startswith("PYTHONPYCACHEPREFIX=")]
    assert pyc_flags == ["PYTHONPYCACHEPREFIX=/dcp-pytest-tmp/custom-pyc"]

    # 4. Generic profile injects none of these
    gen_cmd = CheckCommand(name="gen", argv=("sh", "-c", "echo hi"), runtime_profile="generic")
    argv4 = ex.build_docker_argv(
        image="alpine:3.20",
        source_dir=tmp_path,
        shared_cache_dir=None,
        cmd=gen_cmd,
        container_name="dcp-gen",
        run_id="vr-4",
    )
    env4 = _extract_env_map(argv4)
    for key in (
        "OPENBLAS_NUM_THREADS",
        "OMP_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
        "VECLIB_MAXIMUM_THREADS",
        "PYTHONPYCACHEPREFIX",
        "PYTHONDONTWRITEBYTECODE",
    ):
        assert key not in env4


# ---------------------------------------------------------------------------
# AC 3: python_monorepo integration-nopg fail-closed split + incremental lint
# ---------------------------------------------------------------------------


def _seed_monorepo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, Path, str]:
    bare = tmp_path / "mono.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "DCP Test")
    for rel, content in files.items():
        dst = work / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "seed")
    _git(work, "push", "origin", "main")
    return bare, work, _git(work, "rev-parse", "HEAD")


def test_python_monorepo_split_non_pg_integration_fail_closed(tmp_path: Path) -> None:
    bare, work, sha = _seed_monorepo(
        tmp_path,
        {
            "pyproject.toml": "[project]\nname = 'demo'\nversion = '0.1.0'\n",
            "alembic/env.py": "# migration\n",
            "src/demo/__init__.py": "",
            "src/demo/orders.py": "def calc(x: int) -> int:\n    return x + 1\n",
            "tests/integration/conftest.py": (
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def raw_engine():\n"
                "    url = 'postgresql://localhost/test'\n"
                "    return url\n\n"
                "@pytest.fixture\n"
                "def clean_tables(raw_engine):\n"
                "    return raw_engine\n\n"
                "@pytest.fixture\n"
                "def mem_client():\n"
                "    return {'ok': True}\n"
            ),
            "tests/integration/db_helper.py": "import asyncpg\ndef make_conn(): return asyncpg\n",
            "tests/integration/test_orders_pure.py": (
                "from demo.orders import calc\n"
                "def test_pure(mem_client):\n"
                "    assert calc(1) == 2 and mem_client['ok']\n"
            ),
            "tests/integration/test_orders_direct_pg.py": (
                "import psycopg\n"
                "from demo.orders import calc\n"
                "def test_direct():\n"
                "    assert calc(2) == 3\n"
            ),
            "tests/integration/test_orders_transitive_fixture.py": (
                "from demo.orders import calc\n"
                "def test_transitive(clean_tables):\n"
                "    assert calc(3) == 4\n"
            ),
            "tests/integration/test_orders_via_helper.py": (
                "from demo.orders import calc\n"
                "from db_helper import make_conn\n"
                "def test_helper():\n"
                "    assert calc(4) == 5 and make_conn\n"
            ),
            "tests/integration/test_orders_syntax_broken.py": (
                "from demo.orders import calc\n"
                "def test_broken(:\n"
            ),
        },
    )

    provider = PythonMonorepoVerifyProvider()

    # 1. Default off: backward-compatible single `integration` lane with PG
    spec_off = ProjectSpec(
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
                "executor": "docker_host",
                "repo_path": str(bare),
                "pytest_argv": ["pytest", "-n", "4", "-q"],
                "pytest_integration_argv": ["pytest", "-n", "2", "-q"],
                "migration_extra_prefixes": ["alembic/"],
            }
        },
    )
    rs_off = provider.build_run_spec(
        spec_off,
        aggregate_key="task:1",
        commit_sha=sha,
        changed_files=("src/demo/orders.py",),
        source_repo_path=str(bare),
        mode="targeted",
    )
    cmds_off = {c.name: c for c in rs_off.commands}
    assert "integration" in cmds_off
    assert "integration-nopg" not in cmds_off
    assert cmds_off["integration"].needs_postgres is True
    assert "tests/integration/test_orders_pure.py" in cmds_off["integration"].argv

    # 2. Enabled: only `test_orders_pure.py` splits to `integration-nopg` (stage 0, no PG, fast resources/argv)
    spec_on = ProjectSpec(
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
                "executor": "docker_host",
                "repo_path": str(bare),
                "split_non_pg_integration": True,
                "pytest_argv": ["pytest", "-n", "4", "-q"],
                "pytest_integration_argv": ["pytest", "-n", "2", "-q"],
                "migration_extra_prefixes": ["alembic/"],
                "lane_resources": {
                    "fast": {"cpus": "3.0", "memory": "6g"},
                    "integration": {"cpus": "2.0", "memory": "8g", "pg_memory": "4g"},
                },
            }
        },
    )
    rs_on = provider.build_run_spec(
        spec_on,
        aggregate_key="task:1",
        commit_sha=sha,
        changed_files=("src/demo/orders.py",),
        source_repo_path=str(bare),
        mode="targeted",
    )
    cmds_on = {c.name: c for c in rs_on.commands}
    assert "integration-nopg" in cmds_on
    assert "integration" in cmds_on
    nopg = cmds_on["integration-nopg"]
    pg = cmds_on["integration"]
    assert nopg.stage == 0
    assert nopg.needs_postgres is False
    assert nopg.cpus == "3.0" and nopg.memory == "6g"  # inherits fast resources
    assert "tests/integration/test_orders_pure.py" in nopg.argv
    assert "-n" not in nopg.argv  # fast xdist tuned off for 1 test file
    assert "alembic" not in nopg.input_paths

    assert pg.stage == 1
    assert pg.needs_postgres is True
    assert "tests/integration/test_orders_pure.py" not in pg.argv
    for expected_pg in (
        "tests/integration/test_orders_direct_pg.py",
        "tests/integration/test_orders_transitive_fixture.py",
        "tests/integration/test_orders_via_helper.py",
        "tests/integration/test_orders_syntax_broken.py",
    ):
        assert expected_pg in pg.argv, expected_pg

    # 3. Pure-only change: NO PG `integration` lane emitted at all!
    rs_pure_only = provider.build_run_spec(
        spec_on,
        aggregate_key="task:2",
        commit_sha=sha,
        changed_files=("tests/integration/test_orders_pure.py",),
        source_repo_path=str(bare),
        mode="targeted",
    )
    cmds_pure = {c.name: c for c in rs_pure_only.commands}
    assert set(cmds_pure) == {"integration-nopg"}
    assert cmds_pure["integration-nopg"].stage == 0
    assert cmds_pure["integration-nopg"].needs_postgres is False

    # 4. Autouse PG fixture in conftest forces entire subtree to PG (fail-closed)
    (work / "tests/integration/conftest.py").write_text(
        "import pytest\n\n@pytest.fixture(autouse=True)\ndef reset_pg():\n    return 'DATABASE_URL'\n",
        encoding="utf-8",
    )
    _git(work, "add", "tests/integration/conftest.py")
    _git(work, "commit", "-m", "autouse pg")
    _git(work, "push", "origin", "main")
    sha_autouse = _git(work, "rev-parse", "HEAD")

    rs_auto = provider.build_run_spec(
        spec_on,
        aggregate_key="task:3",
        commit_sha=sha_autouse,
        changed_files=("tests/integration/test_orders_pure.py",),
        source_repo_path=str(bare),
        mode="targeted",
    )
    cmds_auto = {c.name: c for c in rs_auto.commands}
    assert "integration-nopg" not in cmds_auto
    assert "integration" in cmds_auto and cmds_auto["integration"].needs_postgres is True


def test_python_monorepo_incremental_lint_lane_and_validation(tmp_path: Path) -> None:
    bare, work, base_sha = _seed_monorepo(
        tmp_path,
        {
            "pyproject.toml": "[project]\nname = 'demo'\nversion = '0.1.0'\n",
            "ruff.toml": "line-length = 120\n",
            "src/demo/__init__.py": "",
            "src/demo/keep.py": "X = 1\n",
            "src/demo/drop.py": "Y = 2\n",
            "tests/unit/test_keep.py": "from demo.keep import X\ndef test_x(): assert X == 1\n",
        },
    )
    (work / "src/demo/keep.py").write_text("X = 2\n", encoding="utf-8")
    (work / "src/demo/drop.py").unlink()
    (work / "README.md").write_text("notes\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "edit and delete")
    _git(work, "push", "origin", "main")
    head = _git(work, "rev-parse", "HEAD")

    provider = PythonMonorepoVerifyProvider()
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
                "incremental_lint_argv": ["ruff", "check"],
            }
        },
    )
    rs = provider.build_run_spec(
        spec,
        aggregate_key="task:lint",
        commit_sha=head,
        changed_files=("src/demo/keep.py", "src/demo/drop.py", "README.md"),
        source_repo_path=str(bare),
        mode="targeted",
    )
    cmds = {c.name: c for c in rs.commands}
    assert "lint" in cmds
    lint = cmds["lint"]
    assert lint.stage == 0
    assert lint.needs_postgres is False
    # Deleted `src/demo/drop.py` and non-Python `README.md` are excluded!
    assert lint.argv == ("ruff", "check", "src/demo/keep.py")
    assert set(lint.input_paths) == {"src/demo/keep.py", "pyproject.toml", "ruff.toml"}

    # Non-Python changes produce no `lint` lane
    rs_doc = provider.build_run_spec(
        spec,
        aggregate_key="task:doc",
        commit_sha=head,
        changed_files=("README.md",),
        source_repo_path=str(bare),
        mode="targeted",
    ) if False else None
    assert rs_doc is None  # docs-only with no governance raises no_matching_commands when lint is skipped
    with pytest.raises(ValidationError, match="no_matching_commands"):
        provider.build_run_spec(
            spec,
            aggregate_key="task:doc",
            commit_sha=head,
            changed_files=("README.md",),
            source_repo_path=str(bare),
            mode="targeted",
        )

    # Validation rejects bad config types
    for bad_cfg in (
        {"strategy": "python_monorepo", "split_non_pg_integration": "yes"},
        {"strategy": "python_monorepo", "pg_integration_markers": "psycopg"},
        {"strategy": "python_monorepo", "incremental_lint_argv": ["   "]},
    ):
        bad_spec = ProjectSpec(
            project_id="bad",
            provider="local",
            host="localhost",
            repository_id="bad",
            repository_slug="org/bad",
            default_branch="main",
            adapter="generic.v1",
            config={"verify": bad_cfg},
        )
        with pytest.raises(ValidationError):
            provider.build_run_spec(
                bad_spec,
                aggregate_key="task:bad",
                commit_sha=head,
                changed_files=("src/demo/keep.py",),
                source_repo_path=str(bare),
            )


# ---------------------------------------------------------------------------
# AC 4: Warm worktree incremental bind-access permissions
# ---------------------------------------------------------------------------


def test_warm_worktree_incremental_bind_access_and_fail_closed_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.name", "DCP Test")
    _git(repo, "config", "user.email", "test@example.test")

    secret = tmp_path / "host-secret.txt"
    secret.write_text("secret", encoding="utf-8")
    secret.chmod(0o600)

    (repo / "src").mkdir()
    (repo / "src" / "keep.py").write_text("KEEP = 1\n", encoding="utf-8")
    (repo / "src" / "edit.py").write_text("EDIT = 1\n", encoding="utf-8")
    (repo / "src" / "remove.py").write_text("REMOVE = 1\n", encoding="utf-8")
    (repo / "ext_link").symlink_to(secret)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "c1")
    c1 = _git(repo, "rev-parse", "HEAD")

    (repo / "src" / "edit.py").write_text("EDIT = 2\n", encoding="utf-8")
    (repo / "src" / "remove.py").unlink()
    (repo / "pkg" / "deep").mkdir(parents=True)
    (repo / "pkg" / "deep" / "added.py").write_text("ADDED = True\n", encoding="utf-8")
    (repo / "scripts").mkdir()
    run_sh = repo / "scripts" / "run.sh"
    run_sh.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    run_sh.chmod(0o755)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "c2")
    c2 = _git(repo, "rev-parse", "HEAD")

    ws = WorkspaceManager(tmp_path / "ws", warm_pool_size=1)
    user1 = f"{os.getuid() + 1}:{os.getgid()}"
    user2 = f"{os.getuid() + 2}:{os.getgid()}"

    full_walks: list[Path] = []
    inc_calls: list[tuple[Path, tuple[str, ...]]] = []
    orig_full = ws_mod._grant_tree_bind_access
    orig_inc = ws_mod.grant_incremental_bind_access

    def spy_full(root: Path, *args, **kwargs) -> None:
        full_walks.append(root)
        return orig_full(root, *args, **kwargs)

    def spy_inc(source_dir: Path, rel_paths, *args, **kwargs) -> None:
        paths = tuple(rel_paths)
        inc_calls.append((source_dir, paths))
        return orig_inc(source_dir, paths, *args, **kwargs)

    monkeypatch.setattr(ws_mod, "_grant_tree_bind_access", spy_full)
    monkeypatch.setattr(ws_mod, "grant_incremental_bind_access", spy_inc)

    old_mask = os.umask(0o077)
    try:
        # 1. Cold checkout seeds warm slot with full-tree bind access and writes `.dcp-bind-uid`
        with ws.ephemeral_checkout(
            project_id="demo", source_repo=repo, commit_sha=c1, container_user=user1
        ) as p1:
            assert p1.used_warm_pool is False
            assert full_walks.count(p1.source_dir) == 1
            assert inc_calls == []
            assert (p1.work_dir / ".dcp-bind-uid").is_file()

        # 2. Warm checkout c1 -> c2 uses incremental bind access (0 full walks on source_dir!)
        full_walks.clear()
        inc_calls.clear()
        with ws.ephemeral_checkout(
            project_id="demo", source_repo=repo, commit_sha=c2, container_user=user1
        ) as p2:
            assert p2.used_warm_pool is True
            assert p2.source_dir not in full_walks
            assert len(inc_calls) == 1
            assert set(inc_calls[0][1]) == {
                "pkg/deep/added.py",
                "scripts/run.sh",
                "src/edit.py",
                "src/remove.py",
            }
            # New/modified files & parent dirs have full container permissions, .git stays readonly
            assert (p2.source_dir / "src" / "edit.py").stat().st_mode & 0o060 == 0o060
            assert (p2.source_dir / "pkg").stat().st_mode & 0o070 == 0o070
            assert (p2.source_dir / "pkg" / "deep").stat().st_mode & 0o070 == 0o070
            assert (p2.source_dir / "pkg" / "deep" / "added.py").stat().st_mode & 0o060 == 0o060
            assert (p2.source_dir / "scripts" / "run.sh").stat().st_mode & 0o070 == 0o070
            assert (p2.source_dir / ".git").stat().st_mode & 0o040
            assert not (p2.source_dir / ".git").stat().st_mode & 0o022
            assert secret.stat().st_mode & 0o777 == 0o600
            # Simulate container deleting a tracked file inside the worktree
            (p2.source_dir / "src" / "keep.py").unlink()

        # 3. Same-commit warm checkout after tracked file deletion repairs the restored dirty path incrementally
        full_walks.clear()
        inc_calls.clear()
        with ws.ephemeral_checkout(
            project_id="demo", source_repo=repo, commit_sha=c2, container_user=user1
        ) as p3:
            assert p3.used_warm_pool is True
            assert p3.source_dir not in full_walks
            assert len(inc_calls) == 1
            assert "src/keep.py" in inc_calls[0][1]
            assert (p3.source_dir / "src" / "keep.py").stat().st_mode & 0o060 == 0o060

        # 4. Fail-closed fallback on UID mismatch
        full_walks.clear()
        inc_calls.clear()
        with ws.ephemeral_checkout(
            project_id="demo", source_repo=repo, commit_sha=c2, container_user=user2
        ) as p4:
            assert p4.used_warm_pool is True
            assert full_walks.count(p4.source_dir) == 1
            assert inc_calls == []
            marker_file = p4.work_dir / ".dcp-bind-uid"
            assert marker_file.is_file()

        # 5. Fail-closed fallback when marker is missing or corrupted
        marker_file.write_text("{corrupt", encoding="utf-8")
        full_walks.clear()
        inc_calls.clear()
        with ws.ephemeral_checkout(
            project_id="demo", source_repo=repo, commit_sha=c2, container_user=user2
        ) as p5:
            assert p5.used_warm_pool is True
            assert full_walks.count(p5.source_dir) == 1
            assert inc_calls == []

        # 6. Fail-closed fallback after an intermediate container_user=None checkout
        with ws.ephemeral_checkout(
            project_id="demo", source_repo=repo, commit_sha=c1, container_user=None
        ):
            pass
        full_walks.clear()
        inc_calls.clear()
        with ws.ephemeral_checkout(
            project_id="demo", source_repo=repo, commit_sha=c2, container_user=user2
        ) as p6:
            assert p6.used_warm_pool is True
            assert full_walks.count(p6.source_dir) == 1
            assert inc_calls == []
            assert (p6.source_dir / "pkg" / "deep" / "added.py").stat().st_mode & 0o060 == 0o060
            assert secret.stat().st_mode & 0o777 == 0o600
    finally:
        os.umask(old_mask)
