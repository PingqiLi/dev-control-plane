"""God-file line-count ratchet guard for `src/dcp/**/*.py`.

New modules under `src/dcp/` must stay <= 1200 lines. Existing grandfathered modules
above 1200 lines are pinned to their current line-count ceiling: they may shrink or stay
flat, never grow net lines. When adding substantial logic to a grandfathered file, extract
cohesive helpers into a sibling module (same directory or `<stem>/` subpackage) — DCP
auto-allows new sibling split modules and standalone test files without expanding `owned_paths`.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC_DCP = ROOT / "src" / "dcp"

MAX_NEW_MODULE_LINES = 1200

# Grandfathered ceilings (ratchet-only: lower when files shrink, never raise).
GRANDFATHERED_LINE_CEILINGS: dict[str, int] = {
    "src/dcp/executors/acceptance_reviewer.py": 4312,
    "src/dcp/cli/main.py": 2620,
    "src/dcp/server/routers/tasks.py": 1454,
    "src/dcp/core/tasks/leases.py": 2682,
    "src/dcp/cli/workspace_guard.py": 2479,
    "src/dcp/server/worker.py": 2373,
    "src/dcp/core/db.py": 1651,
    "src/dcp/pipeline/issue_sync.py": 1971,
    "src/dcp/plugins/python_monorepo.py": 1897,
    "src/dcp/pipeline/goal_catalog.py": 1746,
    "src/dcp/server/ui/cards.py": 1558,
    "src/dcp/server/ui/scorecard.py": 1430,
    "src/dcp/executors/docker_host.py": 1233,
}


def test_src_dcp_modules_respect_god_file_line_ratchet() -> None:
    violations: list[str] = []
    for py_file in sorted(SRC_DCP.rglob("*.py")):
        rel = py_file.relative_to(ROOT).as_posix()
        line_count = len(py_file.read_text(encoding="utf-8").splitlines())
        limit = GRANDFATHERED_LINE_CEILINGS.get(rel, MAX_NEW_MODULE_LINES)
        if line_count > limit:
            violations.append(
                f"{rel}: {line_count} lines exceeds limit {limit} "
                "(extract cohesive logic into a sibling module or <stem>/ subpackage)"
            )
    assert not violations, (
        "God-file line-count ratchet exceeded:\n  - " + "\n  - ".join(violations)
    )


def test_grandfathered_ceilings_are_strictly_above_new_module_cap() -> None:
    for rel, ceiling in GRANDFATHERED_LINE_CEILINGS.items():
        assert rel.startswith("src/dcp/") and rel.endswith(".py"), rel
        assert ceiling > MAX_NEW_MODULE_LINES, f"{rel} ceiling {ceiling} should be removed if <= {MAX_NEW_MODULE_LINES}"


GRANDFATHERED_FRONTEND_LINE_CEILINGS = {
    "app.js": 4490,
    "dag.js": 5240,
    "app.css": 4248,
    "dag.css": 1390,
}


def test_frontend_line_ratchet():
    assets = SRC_DCP / "server/ui/assets"
    for path in assets.rglob("*"):
        if path.suffix in (".css", ".js"):
            limit = GRANDFATHERED_FRONTEND_LINE_CEILINGS.get(path.relative_to(assets).as_posix(), 1200)
            assert len(path.read_text().splitlines()) <= limit, path


MAX_NEW_FUNCTION_LINES = 250
GRANDFATHERED_FUNCTION_LINE_CEILINGS = {
    "cli/acceptance.py:_run_single_acceptance_batch": 639,
    "cli/main.py:build_parser": 878,
    "cli/main.py:_dispatch_task_command": 314,
    "core/tasks/board.py:TaskBoard.update_task": 300,
    "core/tasks/leases.py:TaskLeasesMixin.submit_decision": 335,
    "core/tasks/migration.py:TaskMigrationMixin.rekey_local_task": 328,
    "core/tasks/sync_state.py:TaskSyncStateMixin.upsert_external_task": 358,
    "executors/acceptance_reviewer.py:run_per_task_reviewers_parallel": 816,
    "executors/acceptance_reviewer.py:merge_batch_verdicts": 465,
    "pipeline/goal_catalog.py:validate_catalog_governance_diff": 261,
    "pipeline/issue_sync.py:sync_issues_to_board": 352,
    "plugins/python_monorepo.py:_discover_targets_from_repo": 346,
    "plugins/python_monorepo.py:PythonMonorepoVerifyProvider.build_run_spec": 319,
    "server/routers/deliver.py:DeliverRouterMixin._handle_land": 309,
    "server/routers/guide_builder.py:build_guide": 313,
    "server/routers/tasks.py:TasksRouterMixin._update_task_impl": 252,
    "server/ui/board.py:render_board_page": 654,
    "server/ui/cards.py:render_attention_section": 372,
    "server/ui/cards.py:_compute_task_card_meta": 255,
    "server/ui/cards.py:render_task_groups": 698,
    "server/ui/cards.py:render_task_groups._render_task_card": 281,
    "server/ui/chrome.py:render_sidebar_and_cross_project": 332,
    "server/ui/delivery.py:render_status_and_review_panel": 339,
    "server/ui/delivery.py:render_delivery_panel": 330,
    "server/ui/details.py:render_task_details_html": 639,
    "server/ui/scorecard.py:render_progress_panel": 530,
    "server/worker.py:_pre_land_review": 268,
    "server/worker.py:_execute_operation": 1009,
}


def _function_spans(path):
    import ast

    def visit(node, scope):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                nested = (*scope, child.name)
                if not isinstance(child, ast.ClassDef):
                    key = f"{path.relative_to(SRC_DCP).as_posix()}:{'.'.join(nested)}"
                    yield key, child.end_lineno - child.lineno + 1
                yield from visit(child, nested)
            else:
                yield from visit(child, scope)
    yield from visit(ast.parse(path.read_text()), ())


def test_function_line_ratchet():
    violations = []
    for path in SRC_DCP.rglob("*.py"):
        for key, length in _function_spans(path):
            limit = GRANDFATHERED_FUNCTION_LINE_CEILINGS.get(key, MAX_NEW_FUNCTION_LINES)
            if length > limit:
                violations.append(f"{key}: {length} lines exceeds {limit}")
    assert not violations, "\n".join(violations)
