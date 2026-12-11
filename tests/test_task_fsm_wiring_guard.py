"""Permanent cross-surface wiring guard anchored on `src/dcp/core/tasks/fsm.py`.

Prevents regressions where backend task states, endpoints, or decision actions are added
without wiring CLI subcommands, TaskBoard UI API routes, Patrol action allowlists, or `dcp guide`.
"""

from __future__ import annotations

import argparse
import ast
import re
from pathlib import Path

from dcp.cli.main import build_parser
from dcp.core import ProjectSpec, StateDB
from dcp.core.tasks import (
    BLOCK_KINDS,
    DECISION_ACTIONS,
    DECISION_ACTION_SET,
    ESCALATION_KINDS,
    SERVER_ONLY_ESCALATION_KINDS,
    TASK_FSM_BY_NAME,
    TASK_FSM_TRANSITIONS,
    TASK_STATES,
    allowed_ui_actions_for_state,
    can_transition,
)
from dcp.server import ControlPlaneApp

# Non-FSM administrative collection routes under `/v1/projects/{pid}/tasks/*`
_ALLOWED_NON_FSM_TASK_MUTATION_ROUTES: frozenset[str] = frozenset(
    {
        "POST /v1/projects/{pid}/tasks/sync-github",
    }
)


def _subparsers_map(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    raise AssertionError(f"no subparsers found on {parser.prog}")


def _find_arg_action(parser: argparse.ArgumentParser, opt: str) -> argparse.Action:
    for action in parser._actions:
        if opt in action.option_strings:
            return action
    raise AssertionError(f"option {opt!r} not found on parser {parser.prog!r}")


def _route_matches(app: ControlPlaneApp, method: str, sample_path: str) -> bool:
    for route in app._routes:
        if route.method == method and route.pattern.match(sample_path) is not None:
            return True
    return False


def _canonicalize_route_pattern(method: str, pattern: str) -> str:
    s = pattern
    if s.startswith("^"):
        s = s[1:]
    if s.endswith("$"):
        s = s[:-1]
    s = re.sub(r"\(\?P<(\w+)>[^)]+\)", r"{\1}", s)
    return f"{method} {s}"


def test_fsm_api_endpoints_registered_in_app_routes(tmp_path):
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    for spec in TASK_FSM_TRANSITIONS:
        assert spec.api_endpoint, f"FSM transition {spec.name!r} is missing api_endpoint"
        method, template = spec.api_endpoint.split(" ", 1)
        sample_v1 = template.format(pid="demo", tid="T-1")
        assert _route_matches(app, method, sample_v1), f"Unregistered v1 API route for FSM {spec.name!r}: {spec.api_endpoint}"


def test_all_task_write_api_routes_declared_in_fsm(tmp_path):
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    declared_api = {spec.api_endpoint for spec in TASK_FSM_TRANSITIONS if spec.api_endpoint}
    rogue: list[str] = []
    for route in app._routes:
        if route.method not in ("POST", "PATCH", "PUT", "DELETE"):
            continue
        pat = route.pattern.pattern
        if not pat.startswith(r"^/v1/projects/(?P<pid>[^/]+)/tasks"):
            continue
        canonical = _canonicalize_route_pattern(route.method, pat)
        if canonical not in declared_api and canonical not in _ALLOWED_NON_FSM_TASK_MUTATION_ROUTES:
            rogue.append(canonical)
    assert not rogue, (
        f"Found undocumented task mutation routes missing from src/dcp/core/tasks/fsm.py: {rogue}"
    )


def test_fsm_ui_endpoints_registered_and_aligned_with_allowed_ui_actions(tmp_path):
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    declared_ui: set[str] = set()
    for spec in TASK_FSM_TRANSITIONS:
        if "operator_ui" in spec.actors:
            assert spec.ui_endpoint, f"FSM transition {spec.name!r} declares operator_ui actor without ui_endpoint"
        if spec.ui_endpoint:
            declared_ui.add(spec.ui_endpoint)
            method, template = spec.ui_endpoint.split(" ", 1)
            sample = template.format(pid="demo", tid="T-1")
            assert _route_matches(app, method, sample), (
                f"Unregistered UI API route for FSM {spec.name!r}: {spec.ui_endpoint}"
            )

    rogue_ui: list[str] = []
    for route in app._routes:
        if route.method not in ("POST", "PATCH", "PUT", "DELETE"):
            continue
        pat = route.pattern.pattern
        if not pat.startswith(r"^/ui/api/projects/(?P<pid>[^/]+)/tasks"):
            continue
        canonical = _canonicalize_route_pattern(route.method, pat)
        if canonical == "POST /ui/api/projects/{pid}/tasks/sync-github":
            continue
        if canonical not in declared_ui:
            rogue_ui.append(canonical)
    assert not rogue_ui, f"Found UI task mutation routes missing from fsm.py: {rogue_ui}"

    ui_action_to_fsm = {"edit": "update_spec", "reopen": "requeue", "decision": "submit_decision"}
    for state in TASK_STATES:
        actions = allowed_ui_actions_for_state(state)
        for act in actions:
            fsm_name = ui_action_to_fsm.get(act, act)
            assert fsm_name in TASK_FSM_BY_NAME, f"allowed_ui_actions_for_state({state!r}) returned unknown action {act!r}"
            assert TASK_FSM_BY_NAME[fsm_name].ui_endpoint, f"UI action {act!r} ({fsm_name}) has no ui_endpoint in fsm.py"
            assert can_transition(fsm_name, state), f"UI action {act!r} ({fsm_name}) not allowed from state {state!r}"


def test_fsm_cli_subcommands_and_choices_aligned():
    parser = build_parser()
    top = _subparsers_map(parser)
    assert "task" in top
    assert "notify" in top

    task_subs = _subparsers_map(top["task"])
    for spec in TASK_FSM_TRANSITIONS:
        if "agent_cli" in spec.actors:
            assert spec.cli_subcommand, f"FSM transition {spec.name!r} declares agent_cli actor without cli_subcommand"
        if spec.cli_subcommand:
            assert spec.cli_subcommand in task_subs, (
                f"FSM transition {spec.name!r} expects `dcp task {spec.cli_subcommand}` but CLI parser lacks it"
            )

    # Decision action choices must exactly match fsm.DECISION_ACTIONS
    dec_action_arg = _find_arg_action(task_subs["decision"], "--action")
    assert set(dec_action_arg.choices or ()) == set(DECISION_ACTIONS)

    # Block kind choices must exactly match fsm.BLOCK_KINDS
    blk_kind_arg = _find_arg_action(task_subs["block"], "--kind")
    assert set(blk_kind_arg.choices or ()) == set(BLOCK_KINDS)
    add_blk_kind_arg = _find_arg_action(task_subs["add"], "--block-kind")
    assert set(add_blk_kind_arg.choices or ()) == set(BLOCK_KINDS)

    # Escalate kind choices must exactly match public escalation kinds
    esc_kind_arg = _find_arg_action(task_subs["escalate"], "--kind")
    assert set(esc_kind_arg.choices or ()) == set(ESCALATION_KINDS) - set(SERVER_ONLY_ESCALATION_KINDS)

    # Notify subcommand family complete
    notify_subs = _subparsers_map(top["notify"])
    expected_notify = {"status", "list", "test", "claim", "settle", "reconcile"}
    assert expected_notify <= set(notify_subs.keys())


def test_patrol_has_no_task_mutation_transitions():
    for transition in TASK_FSM_TRANSITIONS:
        assert "patrol" not in transition.actors
        assert not hasattr(transition, "patrol_action")


def test_project_guide_exposes_fsm_commands_and_concise_markdown(tmp_path):
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="local",
            repository_id="demo",
            repository_slug="local/demo",
            default_branch="main",
            adapter="generic.v1",
            config={},
        )
    )
    resp = app.dispatch("GET", "/v1/projects/demo/guide")
    assert resp.status == 200
    cmds = resp.body["commands"]
    for key in ("add", "update", "claim", "block", "unblock", "escalate", "decision", "evidence_wait", "rebuttal", "land"):
        assert key in cmds, f"dcp guide commands missing key {key!r}"
    md = resp.body["markdown"]
    assert "dcp task escalate" in md
    assert "dcp task block" in md
    assert "dcp task evidence-wait" in md
    assert "dcp task rebuttal" in md
    assert len(md.splitlines()) <= 30


_TASK_UPDATE = re.compile(
    r'\bUPDATE\s+(?:OR\s+\w+\s+)?(?:main\.)?["`\[]?tasks["`\]]?\s+SET\s+'
    r'(.*?)(?=\b(?:WHERE|RETURNING|ORDER\s+BY|LIMIT)\b|;|$)', re.I | re.S,
)
_STATE_ASSIGNMENT = re.compile(r'(?:^|,)\s*["`\[]?state["`\]]?\s*=', re.I)


def _direct_task_state_writes(source: str) -> set[int]:
    violations = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.JoinedStr):
            sql = "".join(part.value if isinstance(part, ast.Constant) else "?" for part in node.values)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            sql = node.value
        else:
            continue
        if any(_STATE_ASSIGNMENT.search(m[1]) for m in _TASK_UPDATE.finditer(sql)):
            violations.add(node.lineno)
    return violations


def test_task_state_sql_stays_in_core_fsm():
    root = Path(__file__).resolve().parents[1] / "src/dcp"
    violations = []
    for path in root.rglob("*.py"):
        if path == root / "core/db.py" or path.is_relative_to(root / "core/tasks"):
            continue
        violations.extend((path.relative_to(root), line) for line in _direct_task_state_writes(path.read_text()))
    assert violations == []


def test_direct_state_write_detector():
    assert _direct_task_state_writes('db.execute("UPDATE tasks SET state = ?")') == {1}
    assert _direct_task_state_writes('db.execute(f"UPDATE tasks SET title={title}, " "state=?")') == {1}
    assert not _direct_task_state_writes('db.execute("UPDATE tasks SET priority = 1 WHERE state = ?")')
