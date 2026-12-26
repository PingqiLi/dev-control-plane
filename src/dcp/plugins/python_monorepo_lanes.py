"""Fail-closed PG integration splitting and incremental lint lane helpers for `python_monorepo`."""

from __future__ import annotations

import ast
import subprocess
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from ..core.contracts import CheckCommand
from .python_test_inputs import _batch_read_git_blobs, _list_repo_py_files, analyze_test_cache_inputs

DEFAULT_PG_INTEGRATION_MARKERS: tuple[str, ...] = (
    "psycopg",
    "asyncpg",
    "pg8000",
    "postgresql",
    "postgres",
    "DATABASE_URL",
    "DCP_TEST_PG_URL",
    "pg_url",
    "pg_dsn",
    "pg_engine",
    "pg_session",
    "pg_pool",
    "pg_conn",
    "pg_db",
    "db_session",
    "db_engine",
    "async_session",
    "create_async_engine",
    "alembic",
    "initdb",
    "pg_ctl",
    "pg_isready",
    "pg_dump",
    "psql",
    "pytest.mark.postgres",
    "pytest.mark.pg",
    "pytest.mark.database",
    "pytest.mark.db",
)

_LINT_CONFIG_CANDIDATES: tuple[str, ...] = ("ruff.toml", ".ruff.toml")


def _text_has_marker(text: str, lowered_markers: tuple[str, ...]) -> bool:
    folded = text.casefold()
    return any(marker in folded for marker in lowered_markers)


def _is_pytest_fixture_decorator(dec: ast.AST) -> tuple[bool, bool, str | None]:
    """Return `(is_fixture, autouse, explicit_name)` for a decorator AST node."""
    target = dec.func if isinstance(dec, ast.Call) else dec
    is_fix = (
        (isinstance(target, ast.Name) and target.id == "fixture")
        or (isinstance(target, ast.Attribute) and target.attr == "fixture")
    )
    if not is_fix:
        return False, False, None
    autouse = False
    explicit_name: str | None = None
    if isinstance(dec, ast.Call):
        for kw in dec.keywords:
            if kw.arg == "autouse":
                if isinstance(kw.value, ast.Constant) and kw.value.value is False:
                    autouse = False
                else:
                    # Non-False or dynamic autouse -> treat conservatively as True.
                    autouse = True
            elif kw.arg == "name" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                explicit_name = kw.value.value
    return True, autouse, explicit_name


def _func_param_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    args = node.args
    names = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    names.discard("self")
    names.discard("cls")
    return names


def _extract_usefixtures_and_dynamic(tree: ast.AST) -> tuple[set[str], bool]:
    """Extract fixture names referenced via `usefixtures` or `getfixturevalue`, plus dynamic flag."""
    refs: set[str] = set()
    dynamic = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_usefixtures = (
            (isinstance(func, ast.Attribute) and func.attr == "usefixtures")
            or (isinstance(func, ast.Name) and func.id == "usefixtures")
        )
        if is_usefixtures:
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    refs.add(arg.value)
                else:
                    dynamic = True
            continue
        is_getfix = (
            (isinstance(func, ast.Attribute) and func.attr == "getfixturevalue")
            or (isinstance(func, ast.Name) and func.id == "getfixturevalue")
        )
        if is_getfix:
            if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                refs.add(node.args[0].value)
            else:
                dynamic = True
    return refs, dynamic


def _analyze_conftest(
    raw_bytes: bytes | None,
    lowered_markers: tuple[str, ...],
) -> tuple[bool, frozenset[str]]:
    """Inspect a `conftest.py` blob and return `(forces_all_pg, pg_fixture_names)`.

    Fail-closed: unreadable/unparseable conftest, top-level PG signal outside non-autouse
    fixture bodies, or any autouse fixture referencing PG forces the entire subtree to PG.
    """
    if raw_bytes is None:
        return True, frozenset()
    try:
        source = raw_bytes.decode("utf-8")
        tree = ast.parse(source)
    except (UnicodeDecodeError, SyntaxError, ValueError, RecursionError):
        return True, frozenset()

    lines = source.splitlines()

    def _node_text(node: ast.AST) -> str:
        start = getattr(node, "lineno", None)
        end = getattr(node, "end_lineno", None)
        if start is None or end is None:
            return ""
        return "\n".join(lines[max(0, start - 1) : end])

    # Fixture metadata: name -> (autouse, direct_pg_hit, param_and_ref_deps)
    fixtures: dict[str, tuple[bool, bool, set[str]]] = {}
    fixture_ranges: list[tuple[int, int]] = []
    # Also scan module-level non-fixture statements (except plain imports) for top-level PG usage.
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            matched_fix = False
            autouse = False
            fix_name = stmt.name
            for dec in stmt.decorator_list:
                is_fix, dec_auto, dec_name = _is_pytest_fixture_decorator(dec)
                if is_fix:
                    matched_fix = True
                    autouse = autouse or dec_auto
                    if dec_name:
                        fix_name = dec_name
            if matched_fix:
                start = getattr(stmt, "lineno", 1)
                end = getattr(stmt, "end_lineno", start)
                fixture_ranges.append((start, end))
                body_text = _node_text(stmt)
                direct_hit = _text_has_marker(body_text, lowered_markers)
                ref_names, dyn = _extract_usefixtures_and_dynamic(stmt)
                if dyn:
                    direct_hit = True
                deps = _func_param_names(stmt) | ref_names
                prev = fixtures.get(fix_name)
                if prev is not None:
                    fixtures[fix_name] = (prev[0] or autouse, prev[1] or direct_hit, prev[2] | deps)
                else:
                    fixtures[fix_name] = (autouse, direct_hit, deps)
                continue
            # Regular helper function defined inside conftest.py: record if it hits PG markers
            # so any fixture calling it is conservatively treated as PG-using.
            if _text_has_marker(_node_text(stmt), lowered_markers):
                fixtures[f"__helper__:{stmt.name}"] = (False, True, set())
                fixture_ranges.append((getattr(stmt, "lineno", 1), getattr(stmt, "end_lineno", 1)))
                continue
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            # Plain imports (e.g. `import psycopg` used inside a non-autouse fixture) do not
            # by themselves connect to Postgres; helper/fixture bodies capture actual usage.
            continue
        # Any other top-level executable statement touching PG markers (e.g., module-level engine
        # or pytest_configure hook) forces all tests under this conftest to PG.
        if _text_has_marker(_node_text(stmt), lowered_markers):
            return True, frozenset()

    # Any fixture referencing a PG helper name in its body also gets marked direct_hit.
    pg_helpers = {k.split(":", 1)[1] for k, v in fixtures.items() if k.startswith("__helper__:") and v[1]}
    pg_names: set[str] = {
        name for name, (_, hit, _) in fixtures.items() if hit and not name.startswith("__helper__:")
    }
    if pg_helpers:
        for stmt in tree.body:
            if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            fix_name: str | None = None
            for dec in stmt.decorator_list:
                is_fix, _, dec_name = _is_pytest_fixture_decorator(dec)
                if is_fix:
                    fix_name = dec_name or stmt.name
                    break
            if fix_name is None or fix_name in pg_names:
                continue
            for sub in ast.walk(stmt):
                if isinstance(sub, ast.Name) and sub.id in pg_helpers:
                    pg_names.add(fix_name)
                    break

    # Fixed-point closure: fixtures depending on PG fixtures are also PG fixtures.
    changed = True
    while changed:
        changed = False
        for name, (_, _, deps) in fixtures.items():
            if name.startswith("__helper__:") or name in pg_names:
                continue
            if deps & pg_names:
                pg_names.add(name)
                changed = True

    for name in pg_names:
        if fixtures[name][0]:  # autouse=True on a PG fixture -> entire subtree requires PG.
            return True, frozenset(pg_names)
    return False, frozenset(pg_names)


def _test_file_uses_fixtures(source: str, pg_fixtures: frozenset[str]) -> bool:
    """Return True if `source` references any fixture in `pg_fixtures` or uses dynamic fixtures."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return True  # Fail-closed on unparseable test files.

    refs, dynamic = _extract_usefixtures_and_dynamic(tree)
    if dynamic or (pg_fixtures and (refs & pg_fixtures)):
        return True
    if not pg_fixtures:
        return False

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if _func_param_names(node) & pg_fixtures:
                return True
    return False


def partition_integration_tests_for_pg(
    repo_path: Path | None,
    commit_sha: str,
    integration_tests: Sequence[str],
    *,
    markers: Sequence[str] = DEFAULT_PG_INTEGRATION_MARKERS,
    test_roots: tuple[str, ...] = (),
    pg_url_env: str = "DATABASE_URL",
    migration_prefixes: tuple[str, ...] = (),
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split targeted integration tests into `(pg_tests, nopg_tests)` with strict fail-closed semantics.

    Any file that matches a PG marker (directly or via imported test helpers / ancestor conftest
    fixtures), resides under a migration directory, cannot be read/parsed from Git, or has
    incomplete static import analysis remains in `pg_tests`.
    """
    ordered = tuple(dict.fromkeys(integration_tests))
    if not ordered:
        return (), ()
    if (
        repo_path is None
        or not repo_path.exists()
        or not commit_sha
        or commit_sha.startswith("-")
    ):
        return ordered, ()

    raw_markers: list[str] = [str(m).strip() for m in markers if str(m).strip()]
    if pg_url_env and pg_url_env.strip():
        raw_markers.append(pg_url_env.strip())
    for mp in migration_prefixes:
        clean = str(mp).strip("/")
        if clean:
            raw_markers.append(clean)
    lowered_markers = tuple(dict.fromkeys(m.casefold() for m in raw_markers if m))
    if not lowered_markers:
        return ordered, ()

    # Analyze each integration test file's static test/helper/conftest dependencies.
    analyses: dict[str, tuple[str, ...]] = {}
    blobs_needed: set[str] = set(ordered)
    uncertain: set[str] = set()
    for test_path in ordered:
        parts = PurePosixPath(test_path).parts
        if any(seg.casefold() in ("alembic", "migrations") for seg in parts[:-1]):
            uncertain.add(test_path)
            continue
        analysis = analyze_test_cache_inputs(
            repo_path, commit_sha, (test_path,), test_roots=test_roots, require_complete=True,
        )
        if analysis is None:
            uncertain.add(test_path)
            continue
        analyses[test_path] = analysis.test_files
        blobs_needed.update(analysis.test_files)

    existing_py = _list_repo_py_files(repo_path, commit_sha, sorted(blobs_needed))
    blobs = _batch_read_git_blobs(repo_path, commit_sha, sorted(blobs_needed & existing_py))

    # Cache per-conftest analysis so shared ancestor conftests are parsed once.
    conftest_cache: dict[str, tuple[bool, frozenset[str]]] = {}

    def _conftest_info(path: str) -> tuple[bool, frozenset[str]]:
        if path not in conftest_cache:
            conftest_cache[path] = _analyze_conftest(blobs.get(path), lowered_markers)
        return conftest_cache[path]

    pg_tests: list[str] = []
    nopg_tests: list[str] = []
    for test_path in ordered:
        if test_path in uncertain:
            pg_tests.append(test_path)
            continue
        raw = blobs.get(test_path)
        if raw is None:
            pg_tests.append(test_path)
            continue
        try:
            test_text = raw.decode("utf-8")
        except UnicodeDecodeError:
            pg_tests.append(test_path)
            continue
        if _text_has_marker(test_text, lowered_markers):
            pg_tests.append(test_path)
            continue

        dep_files = analyses.get(test_path, ())
        pg_fixtures: set[str] = set()
        needs_pg = False
        for dep in dep_files:
            if dep == test_path:
                continue
            dep_name = PurePosixPath(dep).name
            if dep not in existing_py and dep_name in ("conftest.py", "__init__.py"):
                # Absent ancestor boundary paths emitted by `analyze_test_cache_inputs` for cache keys.
                continue
            if dep_name == "conftest.py":
                forces_all, fix_names = _conftest_info(dep)
                if forces_all:
                    needs_pg = True
                    break
                pg_fixtures.update(fix_names)
                continue
            dep_raw = blobs.get(dep)
            if dep_raw is None:
                needs_pg = True
                break
            try:
                dep_text = dep_raw.decode("utf-8")
            except UnicodeDecodeError:
                needs_pg = True
                break
            if _text_has_marker(dep_text, lowered_markers):
                needs_pg = True
                break

        if needs_pg or _test_file_uses_fixtures(test_text, frozenset(pg_fixtures)):
            pg_tests.append(test_path)
        else:
            nopg_tests.append(test_path)

    return tuple(pg_tests), tuple(nopg_tests)


def plan_integration_nopg_split(
    *,
    repo: Path | None,
    commit_sha: str,
    targeted_integration_tests: tuple[str, ...],
    markers: tuple[str, ...],
    test_roots: tuple[str, ...],
    pg_url_env: str,
    migration_prefixes: tuple[str, ...],
    vcfg: dict[str, Any],
    raw_lane_cmds: dict[str, list[str]],
    broad_args: frozenset[str],
    executor: str,
    fast_prefix: list[str],
    integ_prefix: list[str],
    default_integ_cmd: list[str],
    strip_broad: Any,
    docker_prefix: Any,
    targeted_pytest: Any,
    clamp_integ_xdist: Any,
) -> tuple[tuple[str, ...] | None, tuple[str, ...], list[str], list[str], list[str]]:
    """Split targeted integration tests into PG and non-PG lanes and build their commands."""
    pg_tests, nopg_tests = partition_integration_tests_for_pg(
        repo,
        commit_sha,
        targeted_integration_tests,
        markers=markers,
        test_roots=test_roots,
        pg_url_env=pg_url_env,
        migration_prefixes=migration_prefixes,
    )
    if not nopg_tests:
        return pg_tests, (), default_integ_cmd, [], []
    integ_cmd = [*clamp_integ_xdist(integ_prefix, len(pg_tests)), *pg_tests] if pg_tests else []
    if vcfg.get("pytest_integration_nopg_argv"):
        nopg_prefix = [str(a) for a in vcfg["pytest_integration_nopg_argv"]]
        if executor == "docker_host":
            nopg_prefix = docker_prefix(nopg_prefix)
    elif "integration-nopg" in raw_lane_cmds:
        nopg_prefix = strip_broad(raw_lane_cmds["integration-nopg"], broad_args)
        if executor == "docker_host":
            nopg_prefix = docker_prefix(nopg_prefix)
    else:
        nopg_prefix = list(fast_prefix)
    nopg_cmd = targeted_pytest(nopg_prefix, nopg_tests)
    reasons = [f"integration_nopg_split:pg={len(pg_tests)},nopg={len(nopg_tests)}"]
    return pg_tests, nopg_tests, integ_cmd, nopg_cmd, reasons


def existing_changed_python_files(
    repo_path: Path | None,
    commit_sha: str,
    changed_files: Sequence[str],
) -> tuple[str, ...]:
    """Return sorted changed `.py` files that actually exist in `commit_sha` (skipping deletions)."""
    py_files = tuple(sorted({p for p in changed_files if p.endswith(".py")}))
    if not py_files:
        return ()
    if repo_path is None or not repo_path.exists() or not commit_sha or commit_sha.startswith("-"):
        return py_files
    try:
        raw = subprocess.check_output(
            ["git", "-C", str(repo_path), "ls-tree", "-z", "--name-only", commit_sha, "--", *py_files],
            stderr=subprocess.DEVNULL,
            timeout=15.0,
        )
    except (OSError, subprocess.SubprocessError):
        return py_files
    present = {p for p in raw.decode("utf-8", errors="surrogateescape").split("\0") if p}
    return tuple(sorted(p for p in py_files if p in present))


def _existing_lint_config_files(repo_path: Path | None, commit_sha: str) -> tuple[str, ...]:
    if repo_path is None or not repo_path.exists() or not commit_sha or commit_sha.startswith("-"):
        return ()
    try:
        raw = subprocess.check_output(
            [
                "git",
                "-C",
                str(repo_path),
                "ls-tree",
                "-z",
                "--name-only",
                commit_sha,
                "--",
                *_LINT_CONFIG_CANDIDATES,
            ],
            stderr=subprocess.DEVNULL,
            timeout=15.0,
        )
    except (OSError, subprocess.SubprocessError):
        return ()
    return tuple(sorted(p for p in raw.decode("utf-8", errors="surrogateescape").split("\0") if p))


def build_incremental_lint_command(
    *,
    lint_argv: tuple[str, ...],
    repo_path: Path | None,
    commit_sha: str,
    changed_files: Sequence[str],
    vcfg: dict[str, Any],
    default_timeout: float,
    lane_timeouts: dict[str, float],
    lane_images: dict[str, str],
    base_lane_res: dict[str, Any],
    mode_lane_res: dict[str, Any],
    raw_lane_stages: dict[str, Any],
) -> CheckCommand | None:
    """Build a lightweight stage-0 `lint` CheckCommand for changed existing `.py` files."""
    if not lint_argv:
        return None
    py_targets = existing_changed_python_files(repo_path, commit_sha, changed_files)
    if not py_targets:
        return None

    res_cfg: dict[str, Any] = {}
    if isinstance(base_lane_res.get("lint"), dict):
        res_cfg.update(base_lane_res["lint"])
    if isinstance(mode_lane_res.get("lint"), dict):
        res_cfg.update(mode_lane_res["lint"])

    extra_configs = _existing_lint_config_files(repo_path, commit_sha)
    input_paths = tuple(sorted({*py_targets, "pyproject.toml", *extra_configs}))
    stage = (
        max(0, int(raw_lane_stages["lint"]))
        if "lint" in raw_lane_stages and raw_lane_stages["lint"] is not None
        else 0
    )
    return CheckCommand(
        name="lint",
        argv=(*lint_argv, *py_targets),
        timeout_seconds=lane_timeouts.get("lint", default_timeout),
        cwd_rel=".",
        stage=stage,
        docker_image=lane_images.get("lint"),
        input_paths=input_paths,
        needs_postgres=False,
        tmpfs_size=res_cfg.get("tmpfs_size") or vcfg.get("tmpfs_size") or CheckCommand.tmpfs_size,
        cpus=str(res_cfg["cpus"]) if res_cfg.get("cpus") is not None else None,
        memory=str(res_cfg["memory"]) if res_cfg.get("memory") is not None else None,
        pids_limit=int(res_cfg["pids_limit"]) if res_cfg.get("pids_limit") is not None else None,
    )


def assemble_monorepo_commands(
    *,
    lanes: Sequence[str],
    lane_cmds: dict[str, list[str]],
    lane_inputs: dict[str, tuple[str, ...]],
    lane_images: dict[str, str],
    lane_timeouts: dict[str, float],
    default_timeout: float,
    base_lane_res: dict[str, Any],
    mode_lane_res: dict[str, Any],
    raw_lane_stages: dict[str, Any],
    fail_fast: bool,
    executor: str,
    pythonpath: str,
    frontend_cwd: str,
    pg_url_env: str,
    pg_url_scheme: str,
    default_tmpfs_size: str | None,
    lint_cmd: CheckCommand | None = None,
) -> list[CheckCommand]:
    """Assemble ordered `CheckCommand` entries for monorepo lanes including `integration-nopg` & `lint`."""
    active_lanes = [lane for lane in lanes if lane_cmds.get(lane)]
    has_prereq_lane = any(lane != "integration" for lane in active_lanes) or (lint_cmd is not None)
    commands: list[CheckCommand] = []
    for name in lanes:
        lane = "fast" if name.startswith(("fast-domain-", "fast-shard-")) else name
        argv = lane_cmds.get(name)
        if not argv:
            continue
        is_nopg = lane == "integration-nopg"
        py_env = (
            {"PYTHONPATH": pythonpath}
            if lane in ("fast", "integration", "integration-nopg", "governance") and executor == "docker_host"
            else {}
        )
        res_cfg: dict[str, Any] = {}
        fallback_lane = "fast" if is_nopg else None
        if fallback_lane:
            if isinstance(base_lane_res.get(fallback_lane), dict):
                res_cfg.update(base_lane_res[fallback_lane])
            if isinstance(mode_lane_res.get(fallback_lane), dict):
                res_cfg.update(mode_lane_res[fallback_lane])
        if isinstance(base_lane_res.get(lane), dict):
            res_cfg.update(base_lane_res[lane])
        if isinstance(mode_lane_res.get(lane), dict):
            res_cfg.update(mode_lane_res[lane])

        if lane in lane_timeouts:
            lane_timeout = lane_timeouts[lane]
        elif fallback_lane and fallback_lane in lane_timeouts:
            lane_timeout = lane_timeouts[fallback_lane]
        else:
            lane_timeout = default_timeout

        lane_image = lane_images.get(lane)
        if lane_image is None and fallback_lane:
            lane_image = lane_images.get(fallback_lane)

        if lane in raw_lane_stages and raw_lane_stages[lane] is not None:
            lane_stage = max(0, int(raw_lane_stages[lane]))
        elif fail_fast and lane == "integration" and has_prereq_lane:
            # Gate heavy PG integration behind fast/governance/nopg/lint stage when fail_fast is enabled
            lane_stage = 1
        else:
            lane_stage = 0

        commands.append(
            CheckCommand(
                name=name,
                argv=tuple(str(a) for a in argv),
                timeout_seconds=lane_timeout,
                env=py_env,
                cwd_rel=(frontend_cwd or ".") if lane == "frontend" else ".",
                stage=lane_stage,
                docker_image=lane_image,
                input_paths=lane_inputs.get(name, ()),
                needs_postgres=(lane == "integration"),
                pg_url_env=pg_url_env,
                pg_url_scheme=pg_url_scheme,
                tmpfs_size=res_cfg.get("tmpfs_size") or default_tmpfs_size or CheckCommand.tmpfs_size,
                cpus=str(res_cfg["cpus"]) if res_cfg.get("cpus") is not None else None,
                memory=str(res_cfg["memory"]) if res_cfg.get("memory") is not None else None,
                pids_limit=int(res_cfg["pids_limit"]) if res_cfg.get("pids_limit") is not None else None,
                pg_cpus=str(res_cfg["pg_cpus"]) if res_cfg.get("pg_cpus") is not None else None,
                pg_memory=str(res_cfg["pg_memory"]) if res_cfg.get("pg_memory") is not None else None,
                pg_tmpfs_size=str(res_cfg["pg_tmpfs_size"]) if res_cfg.get("pg_tmpfs_size") is not None else None,
                pg_shm_size=str(res_cfg["pg_shm_size"]) if res_cfg.get("pg_shm_size") is not None else None,
                pg_max_connections=(
                    int(res_cfg["pg_max_connections"]) if res_cfg.get("pg_max_connections") is not None else None
                ),
            )
        )
    if lint_cmd is not None and not any(c.name == lint_cmd.name for c in commands):
        commands.append(lint_cmd)
    return commands
