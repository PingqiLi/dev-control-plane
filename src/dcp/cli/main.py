"""Streamlined CLI for DCP with unified local/remote transport, auto project inference & Pull Runner.

- SIGINT and SIGTERM request a coordinated shutdown through a dedicated watcher.
- Auto-loads `~/.config/dcp/client.toml` (or `DCP_CONFIG` / `--config` / `--core-url`) for everyday
  remote operator commands, while explicit `--db` forces local SQLite direct mode via `_LocalAppClient`.
- Automatically infers `--project` from `--project` > `DCP_PROJECT` > `.dcp.toml`/`.dcp.json` > `git remote -v`.
- Exposes `dcp project` (`register`/`update`/`list`/`show`/`pause`/`resume`), `dcp task`, `dcp schedule`,
  `dcp acceptance`, and `dcp runner`.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
import urllib.error
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from ..core.verify_policy import new_verify_attempt_id
from ..core.service_presence import publish_service, worker_presence
from ..core.review_policy import review_cfg, review_pre_land_cfg, validate_signoff, with_review_section
from .. import __version__
from ..core import Authenticator, ControlPlaneError, ProjectSpec, StateDB, ValidationError
from ..core.projects import validate_git_backup_config, validate_operator_notify_config, validate_patrol_config
from ..core.tasks import (
    TASK_STATES,
    BLOCK_KINDS,
    DECISION_ACTIONS,
    DEFAULT_BLOCK_KIND,
    DEFAULT_ESCALATION_KIND,
    ESCALATION_KINDS,
    SERVER_ONLY_ESCALATION_KINDS,
    normalize_owned_paths,
)
from ..core.logging import (
    DEFAULT_LOG_BACKUP_COUNT, DEFAULT_LOG_MAX_BYTES, close_rotating_handler, configure_rotating_file_logging,
)
from ..core.schema import check_sha256, load_config_file, loads_strict_json
from ..executors import DockerLimits, WorkspaceManager
from ..executors.acceptance_reviewer import run_pre_land_candidate_review
from ..executors.docker_host import parse_container_user
from ..pipeline.compound import load_reviewer_solution_catalog
from ..pipeline.goal_catalog import TASK_TRACK_CHOICES, TASK_TRACK_SPECS
from ..pipeline.merge import prune_project_bare_repos
from ..pipeline.milestone_views import validate_milestone_views_config
from ..server import ControlPlaneApp, CoreHttpClient, PullRunner, TrustedProxyConfig, WorkerPool, create_http_server
from ..server.http import is_loopback_host, validate_http_bind
from ..server.worker import ReviewCancellation, expire_operation_leases, readonly_review_tree
from .shutdown_signals import shutdown_signals
from .acceptance import run_acceptance_review_batch
from .compound import register_compound_subcommands, run_compound_command
from .coord_cli import dispatch_coord_command, local_coord_command, register_coord_subcommands, register_wait, wait_for_task
from .schedule_options import schedule_payload
from .task_selection import orchestration_url, register_selection_commands, selection_query
from .task_dependencies import (
    add_dependency_handoff,
    add_typed_dependency_fields,
    register_dependency_handoff,
    register_typed_dependency_args,
)
from .notify import register_notify_commands, run_notify_command
from .failures_cli import register_failures_commands, run_failures_command
from .patrol import run_patrol_command
from .pre_land_worker import candidate_checkout, drain_pre_land_slots, maybe_compact_preland_workdir
from .preview import local_preview_client
from .runtime_paths import (
    add_runtime_storage_args,
    build_capacity_gate as _capacity_gate,
    resolve_runtime_storage,
)
from .serve_config import load_webhook_secrets
from . import agent_cli, doctor, harness_cli, local_delivery, onboarding, output_views, path_observation, project_policy, quickstart
from .errors import ArgumentParser, BOUNDARY_ERRORS, UsageError, emit_error, report_exception, report_receipt
from .hints import CLI_HELP_EPILOG, ack_command, task_command
from .land_receipt import describe_operation, finish_land
from ..core.verification_evidence import local_checks
from .watch_options import add_watch_options, watch_argv
from .client import (
    CliClient, InvalidResponse,
    _COORD_COMMANDS,
    _default_db_path,
    _find_git_toplevel,
    _LocalAppClient,
    _LocalAppError,
    _q,
    _resolve_project_id, _parse_csv_values, project_harness_registry,
    _resolve_remote_client, validate_connection_target,
)
from .workspace_guard import (
    DEFAULT_BEHIND_WARN_COMMITS,
    resolve_canonical_remote,
    DEFAULT_DAEMON_INTERVAL_SECONDS,
    _git_text,
    bind_task_claim,
    create_worktree,
    extract_git_remotes,
    gc_worktrees,
    install_hooks,
    install_mirror_daemon,
    inspect_hooks,
    inspect_mirrors_health,
    parse_workspace_guard_config,
    read_local_claim_state,
    read_local_dcp_file,
    register_local_mirror,
    run_session_start_cli,
    run_task_watch_cli,
    sync_mirrors,
    trigger_background_mirror_sync,
    uninstall_hooks,
    uninstall_mirror_daemon,
    unregister_local_mirror,
    update_local_claim_ack_rev,
    write_local_claim_state,
)

_UNIFIED_COMMANDS = frozenset({"operations", "status", "guide", "pr", "verify", "schedule", "deliver", "land", "task", "acceptance", "patrol", "compound"}) | _COORD_COMMANDS


def _emit(data: Any) -> int:
    return output_views.emit_json(data)


def _task_state(value: str) -> str:
    if value not in TASK_STATES:
        raise argparse.ArgumentTypeError(f"choose one of {', '.join(TASK_STATES)}; use the rework view for rework")
    return value


def _add_project_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--project",
        default=None,
        help="target project ID (auto-inferred from DCP_PROJECT, .dcp.toml, or git remote when omitted)",
    )


def _add_worktree_options(parser, *, create=False):
    flags = ["--worktree-dir", "--root"] if create else ["--worktree-dir"]
    parser.add_argument(*flags, type=Path, help="override the configured parent directory for new worktrees")
    parser.add_argument("--no-hooks", action="store_true", help="skip the machine-local setup hook")
    parser.add_argument("--no-hydrate", action="store_true", help="skip copying, cloning and sharing local paths")
    parser.add_argument("--no-fetch", action="store_true", help="skip fetching canonical remote before creation")
    parser.add_argument("--mirrors-file", type=Path, help="override local_mirrors.json registry path")


def _add_verify_capacity_args(parser):
    parser.add_argument(
        "--max-verify-memory",
        default=os.environ.get("DCP_MAX_VERIFY_MEMORY") or "32g",
        help="host-wide verification memory budget (e.g. 24g, 48g; env DCP_MAX_VERIFY_MEMORY)",
    )
    parser.add_argument(
        "--max-verify-cpus",
        default=os.environ.get("DCP_MAX_VERIFY_CPUS") or None,
        help="host-wide verification CPU budget (e.g. 10.0; env DCP_MAX_VERIFY_CPUS)",
    )


def _register_task_claim(p_task_sub):
    t_claim = p_task_sub.add_parser("claim", description="Claim a task and record its token in the matching local worktree.")
    _add_project_arg(t_claim)
    t_claim.add_argument("--id", required=True, dest="task_id")
    t_claim.add_argument("--worktree", nargs="?", type=Path, const=True,
                         help="create a bound worktree, or bind an existing checkout at PATH")
    _add_worktree_options(t_claim)
    t_claim.add_argument("--owner", help="Codex and Antigravity use the current session ID; required for other harnesses")
    t_claim.add_argument(
        "--harness",
        default=None,
        metavar="HARNESS",
        help="claiming harness name or registered alias (defaults to DCP_HARNESS)",
    )
    t_claim.add_argument("--author-model", help="optional developing model id")
    t_claim.add_argument("--lease-seconds", type=float, help="optional claim lease TTL in seconds (auto-reclaimed on expiry)")
    t_claim.add_argument(
        "--exclusive-paths", action="extend", nargs="+", metavar="PATH",
        help="advanced: reserve only explicitly permitted project prefixes for this claim. "
             "Disabled by default. Ordinary work needs no reservation. A lease grants no write permission.",
    )
    output_views.add_raw_arg(t_claim)


def build_parser() -> argparse.ArgumentParser:
    parser = ArgumentParser(
        prog="dcp",
        description="DCP: Pluggable, high-efficiency, low-storage development control plane",
        epilog=CLI_HELP_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"dcp {__version__}")
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="local SQLite state DB path (forces local direct mode; default: ~/.local/state/dcp/state.sqlite3)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        help="remote client profile (JSON/TOML; defaults to ~/.config/dcp/client.toml when present)",
    )
    parser.add_argument("--core-url", help="optional remote Core base URL (e.g. http://127.0.0.1:8780)")
    parser.add_argument("--token-env", help="env var name holding Bearer token for --core-url")
    add_runtime_storage_args(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    from . import backup
    backup.register(sub)
    quickstart.register(sub)

    # 1. project
    p_proj = sub.add_parser("project", help="manage registered projects")
    p_proj_sub = p_proj.add_subparsers(dest="action", required=True)
    project_policy.add_arguments(p_proj_sub)
    p_reg = p_proj_sub.add_parser("register", help="register a project from TOML/JSON manifest")
    p_reg.add_argument("manifest", type=Path)
    p_upd = p_proj_sub.add_parser(
        "update",
        help="update an existing registered project config from TOML/JSON manifest or JSON override flags",
    )
    p_upd.add_argument("manifest", nargs="?", type=Path, default=None)
    _add_project_arg(p_upd)
    p_upd.add_argument(
        "--milestone-views-json",
        dest="milestone_views_json",
        default=None,
        help="JSON array (or @file path) configuring declarative project milestone_views",
    )
    p_upd.add_argument(
        "--review-signoff-json",
        default=None,
        help="JSON object (or @file path) configuring review.signoff",
    )
    p_upd.add_argument(
        "--patrol-json",
        dest="patrol_json",
        default=None,
        help="JSON object (or @file path) configuring per-project Flow Patrol settings (e.g. '{\"enabled\": true}')",
    )
    p_upd.add_argument(
        "--operator-notify-json",
        dest="operator_notify_json",
        default=None,
        help="JSON object (or @file path) configuring per-project operator_notify policy",
    )
    p_upd.add_argument(
        "--git-backup-json",
        dest="git_backup_json",
        default=None,
        help="JSON object (or @file path) configuring declarative canonical->remote git_backup policy",
    )
    p_upd.add_argument(
        "--goal-progress-mode",
        dest="goal_progress_mode",
        choices=("weight", "tasks"),
        default=None,
        help="set goal_catalog.progress_mode ('weight' for score weights, 'tasks' for task item completion ratio)",
    )
    p_proj_sub.add_parser("list")
    for act in ("show", "pause", "resume"):
        sp = p_proj_sub.add_parser(act)
        sp.add_argument("project_id")
    p_backup = p_proj_sub.add_parser(
        "backup",
        help="inspect or trigger one-way canonical->remote Git backup sync",
    )
    _add_project_arg(p_backup)
    p_backup.add_argument("--status", action="store_true", help="only show current git_backup status without pushing")
    p_backup.add_argument(
        "--no-force-check",
        action="store_true",
        help="allow fast-skip when local HEAD already matches persisted last_pushed_sha",
    )
    p_backup.add_argument(
        "--allow-disabled",
        action="store_true",
        help="run a one-off backup sync even when config.git_backup.enabled is false",
    )
    p_init = p_proj_sub.add_parser(
        "init",
        help="write or update repository .dcp.toml anchor validated against DCP",
    )
    _add_project_arg(p_init)
    p_init.add_argument(
        "--task-authority",
        choices=("dcp", "github_mirror"),
        default=None,
        help="task authority mode written to .dcp.toml (defaults to project config or 'dcp')",
    )
    p_init.add_argument(
        "--path",
        type=Path,
        default=None,
        help="target repository directory or .dcp.toml file path (defaults to git root or CWD)",
    )
    p_init.add_argument("--force", action="store_true", help="overwrite an existing .dcp.toml with different contents")
    p_init.add_argument(
        "--with-workspace-guard",
        action="store_true",
        help="also write a [workspace_guard] configuration section into .dcp.toml",
    )
    p_init.add_argument(
        "--canonical-remote",
        default=None,
        help="git remote name for the canonical bare repository (auto-detected when omitted)",
    )
    p_init.add_argument(
        "--guard-file",
        dest="guard_files",
        action="append",
        default=None,
        help="repo-relative file checked by SessionStart guard (repeatable; default: AGENTS.md)",
    )
    p_init.add_argument(
        "--behind-warn-commits",
        type=int,
        default=None,
        help=f"commit lag threshold triggering SessionStart warning (default: {DEFAULT_BEHIND_WARN_COMMITS})",
    )
    p_init.add_argument(
        "--no-auto-ff-mirror",
        action="store_true",
        help="disable automatic background --ff-only mirror sync for this project",
    )
    p_init.add_argument(
        "--no-register-mirror",
        action="store_true",
        help="do not register this checkout in ~/.config/dcp/local_mirrors.json",
    )

    # 2. status & guide
    p_status = sub.add_parser("status", help="show control plane health, queues, tasks & storage")
    p_status.add_argument("--project", dest="project_id")
    p_status.add_argument("--operation", help="show the receipt for one project operation")
    add_runtime_storage_args(p_status, suppress_defaults=True)

    p_guide = sub.add_parser("guide", help="show dynamic project collaboration guide and standard commands")
    _add_project_arg(p_guide)
    p_guide.add_argument("--compact", action="store_true", help="show essential policy and worker commands")
    p_guide.add_argument("--json", dest="as_json", action="store_true", help="output structured JSON instead of Markdown")

    # 3. pr
    p_pr = sub.add_parser("pr", help="read authoritative readiness gate")
    _add_project_arg(p_pr)
    p_pr.add_argument("--aggregate")
    p_pr.add_argument("--commit", required=True)

    # 4. verify
    p_ver = sub.add_parser("verify", help="queue exact-commit verification")
    _add_project_arg(p_ver)
    p_ver.add_argument("--aggregate", required=True)
    p_ver.add_argument("--commit", required=True)
    p_ver.add_argument("--base")
    p_ver.add_argument("--mode", choices=["targeted", "full", "precheck"], default="targeted")
    p_ver.add_argument("--full", action="store_true", help="shorthand for --mode full (run complete test suite)")
    p_ver.add_argument("--no-reuse", action="store_true")

    p_ver.add_argument("--operation-id", help="reuse this ID when retrying the same verify request")
    p_sched = sub.add_parser("schedule", help="manage recurring project schedules (e.g. daily/idle full test runs)")
    p_sched_sub = p_sched.add_subparsers(dest="action", required=True)
    s_list = p_sched_sub.add_parser("list", help="list schedules for a project")
    _add_project_arg(s_list)
    s_up = p_sched_sub.add_parser("upsert", help="create or update a recurring schedule")
    _add_project_arg(s_up)
    s_up.add_argument("--id", required=True, dest="schedule_id")
    s_up.add_argument("--kind", default="verify")
    s_up.add_argument("--interval-seconds", type=float, default=86400.0)
    s_up.add_argument("--mode", choices=["targeted", "full"], default="full")
    s_up.add_argument("--branch")
    s_up.add_argument("--window-start", type=float, default=None, help="local start hour [0-24) for off-peak window")
    s_up.add_argument("--window-end", type=float, default=None, help="local end hour [0-24) for off-peak window")
    s_up.add_argument("--tz-offset", type=float, default=8.0, help="timezone UTC offset hours (default 8.0)")
    s_up.add_argument("--idle-only", action="store_true", help="defer until no active operations are running")
    s_up.add_argument("--min-idle-seconds", type=float, default=0.0)
    s_up.add_argument("--skip-if-unchanged", action="store_true", help="skip run if branch HEAD unchanged since last run")
    s_up.add_argument("--disabled", action="store_true")
    s_del = p_sched_sub.add_parser("delete", help="delete a schedule")
    _add_project_arg(s_del)
    s_del.add_argument("--id", required=True, dest="schedule_id")

    # 4b. patrol & compound
    p_pat = sub.add_parser("patrol", help="inspect current board health")
    p_pat_sub = p_pat.add_subparsers(dest="action", required=True)
    _add_project_arg(p_pat_sub.add_parser("status", help="show current board bottlenecks"))
    _add_project_arg(p_pat_sub.add_parser("run", help="refresh the board health snapshot"))
    register_compound_subcommands(sub, _add_project_arg)

    # 5. deliver & land
    p_del = sub.add_parser("deliver", help="low-level fenced delivery without task binding (prefer 'land' for tasks)")
    _add_project_arg(p_del)
    p_del.add_argument("--aggregate", required=True)
    p_del.add_argument("--commit", required=True)

    p_land = sub.add_parser("land", help="submit a task or governance candidate for verified delivery (recommended)",
        description="Confirm the candidate commit is pushed to the authoritative repository/staging ref. "
        "Run dcp land --wait and check operation.state and task_completion.state (done or awaiting_acceptance). "
        "In an interactive bound checkout, wait by default. Use --no-wait for an enqueue receipt. "
        "For scripts, without --wait exit 0 on HTTP 202 only acknowledges enqueue. On timeout retain and execute follow_up_command. "
        "Remote submission can also start the configured background sync of a local mirror.")
    _add_project_arg(p_land)
    wait_mode = p_land.add_mutually_exclusive_group()
    wait_mode.add_argument("--no-wait", action="store_true", help="return the enqueue receipt immediately")
    wait_mode.add_argument("--wait", nargs="?", type=float, const=300, metavar="SECONDS",
                        help="wait for the delivery receipt (default 300 seconds); delivery continues after this wait times out")
    p_land.add_argument("--commit", default="HEAD", help="candidate commit (defaults to HEAD)")
    p_land.add_argument("--no-preflight", action="store_true", help="skip local worktree and push checks")
    p_land.add_argument("--aggregate")
    p_land.add_argument("--task", dest="task_id", help="link a non-empty change to this task under its live project policy")
    p_land.add_argument("--operation-id", help="reuse this delivery operation ID when retrying the same land")
    p_land.add_argument("--supersede", metavar="OPERATION_ID", help="supersede an active delivery operation for this task")
    p_land.add_argument("--claim-token", dest="claim_token", help="optional fencing token from `dcp task claim`")
    p_land.add_argument("--ack-spec-rev", dest="ack_spec_rev", type=int, default=None, help="explicitly acknowledge task spec_rev atomically before landing")
    p_land.add_argument("--author-model", help="optional developing model id (defaults to DCP_AUTHOR_MODEL)")
    for command in (p_del, p_land):
        command.add_argument("--expected-base")
        command.add_argument("--pr", type=int, dest="pr_number")
        command.add_argument("--owner-target")
        command.add_argument("-m", "--commit-message",
                             help="optional explicit commit message for squash/merge landing (auto-synthesized from source commits when omitted)")
    p_land.add_argument("--local-checks-json", metavar="JSON|@FILE",
                        help="local check evidence for an authorized CI exception (command, result, optional log_ref)")
    p_land.add_argument("--skip-ci-reason")
    p_land.add_argument(
        "--catalog-governance-reason",
        dest="catalog_governance_reason",
        help="authorized reason for pure doc/catalog governance change (forbids --task and any earned increase)",
    )
    p_land.add_argument(
        "--comment-affected-issues",
        action="store_true",
        help="post structured audit comments on GitHub Issues affected by a catalog governance land",
    )
    p_land.add_argument("--no-sync-github", action="store_true")

    # 6. task
    p_task = sub.add_parser("task", help="multi-agent Task DAG & path-lease blackboard")
    p_task_sub = p_task.add_subparsers(dest="action", required=True)
    decision = p_task_sub.add_parser("decision", help="submit a task decision")
    _add_project_arg(decision)
    decision.add_argument("--id", required=True, dest="task_id")
    decision.add_argument("--action", dest="decision_action", choices=DECISION_ACTIONS)
    decision.add_argument("--decision-id", dest="decision_id", default=None, help="expected decision_id for CAS stale-decision protection")
    decision.add_argument("--note")
    decision.add_argument("--commit", dest="commit_sha", help="candidate commit for the operator decision")
    decision.add_argument("--ttl-seconds", type=int, help="candidate waiver lifetime in seconds")
    decision.add_argument("--answers", "--answers-json", dest="answers_json", help="JSON array or @file")
    decision.add_argument("--answer", action="append", help="one JSON answer object or @file (repeatable)")
    decision.add_argument("--defer-hours", type=float, default=None, help="optional defer hours for block_and_release_lease")
    decision.add_argument("--block-kind", dest="block_kind", choices=BLOCK_KINDS, default=None, help="optional block_kind for block_and_release_lease")
    track_lines = "\n".join(
        f"    - {sp['track']:9s} -> label `{sp['label']}` — {sp['description']}"
        for sp in TASK_TRACK_SPECS
    )
    t_add = p_task_sub.add_parser(
        "add",
        help="add a structured task to the DAG (run `dcp guide` first for project labels & track policy)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Label roles (keep orthogonal — do not confuse category with track):\n"
            "  1. Category label (--label <category>): selects <PREFIX>-<N> ID (run `dcp guide` for valid labels).\n"
            "  2. Task track (--track <choice>): classifies Goal Catalog scope (projects may customize the gate label via goal_catalog.gate_track_label / gate_scope_labels):\n"
            f"{track_lines}\n\n"
            "Examples:\n"
            '  dcp task add --title "Fix lock leak" --track bug --priority 10 --paths src/lock.py --ac "Unit tests pass"\n'
            '  dcp task add --title "Close gate item" --track gate --priority 10 --paths src/ops.py --ac "E2E smoke green"\n'
            "  Add a configured category when required. Before claiming a gate, bind it to a catalog node or a bound task's depends_on."
        ),
    )
    _add_project_arg(t_add)
    t_add.add_argument(
        "--id",
        dest="task_id",
        default=None,
        help="explicit task ID; omit to auto-assign <PREFIX>-<N> from category label (or T-<N>)",
    )
    t_add.add_argument("--title", required=True, help="concise task title (required)")
    t_add.add_argument(
        "--priority",
        type=int,
        default=100,
        help="scheduling priority 0..10000; smaller is higher priority (P0=10, P1=30, P2=60, default: 100)",
    )
    t_add.add_argument(
        "--track",
        choices=TASK_TRACK_CHOICES,
        default=None,
        help=(
            "explicit Goal Catalog track (shorthand injecting the project's canonical track label): "
            "bug (non-gate defect fix), roadmap (non-gate improvement), chore (maintenance), "
            "post-gate (excluded follow-up), gate (catalog gate blocker; defaults to scope:gate or project gate_track_label). "
            "Required on projects with goal_catalog.require_track_label=true unless an equivalent label is passed via --label."
        ),
    )
    t_add.add_argument(
        "--label",
        dest="labels",
        action="append",
        default=[],
        help="task label (repeatable or comma-separated); include a category label from `dcp guide` for <PREFIX>-<N> IDs and any env/custom labels",
    )
    t_add.add_argument(
        "--highlight",
        nargs="?",
        const="",
        default=None,
        metavar="LABEL",
        help="highlight this task in the DAG view (optionally with a short badge label, e.g. --highlight Milestone); injects dag:highlight[:<LABEL>]",
    )
    t_add.add_argument(
        "--depends-on",
        action="extend",
        nargs="*",
        default=[],
        help="prerequisite task IDs that must finish before this task becomes ready (space or comma separated)",
    )
    register_typed_dependency_args(t_add, is_update=False)
    t_add.add_argument(
        "--paths",
        action="extend",
        nargs="*",
        default=[],
        help="planned repository paths (space or comma separated). Check dcp guide for reservation policy",
    )
    t_add.add_argument(
        "--ac",
        action="extend",
        nargs="*",
        default=[],
        help="verifiable acceptance criterion (repeatable; one concrete check per --ac)",
    )
    t_add.add_argument(
        "--exploratory-ac",
        dest="exploratory_ac",
        action="extend",
        nargs="*",
        default=[],
        help="optional non-blocking exploratory/discovery criterion requiring an evidence-backed conclusion (repeatable)",
    )
    t_add.add_argument("--description", default=None, help="Markdown task specification body (background, constraints, design notes)")
    t_add.add_argument("--description-file", type=Path, default=None, help="read Markdown task specification body from a file (exclusive with --description)")
    t_add.add_argument("--blocked-reason", default=None, help="create task directly in blocked state with an explicit external blocker reason")
    t_add.add_argument(
        "--block-kind",
        dest="block_kind",
        choices=BLOCK_KINDS,
        default=None,
        help="blocked category when --blocked-reason is set (`external_wait` or `parked`)",
    )
    t_add.add_argument("--defer-hours", type=float, default=None, help="hours until automatic wakeup from blocked state (> 0; requires --blocked-reason)")
    t_add.add_argument("--sync-github", action="store_true", help="also create a linked GitHub Issue (Local-First fallback on failure)")

    t_show = p_task_sub.add_parser("show", help="show a single task with full offline description & issue body")
    _add_project_arg(t_show)
    t_show.add_argument("--id", required=True, dest="task_id", help="target task ID (e.g. OPS-96 or T-12)")

    t_upd = p_task_sub.add_parser(
        "update",
        help="update an existing task with audit diff",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Label edit semantics (avoid accidentally wiping category prefix labels):\n"
            "  - --track <choice>             : incremental — adds canonical track label and replaces other default track labels\n"
            "  - --add-label / --remove-label : incremental — preserves existing category and other labels\n"
            "  - --label                      : FULL REPLACEMENT — overwrites ALL existing labels (must re-include category label)\n"
            "  - --clear-labels               : removes all labels (cannot combine with --track / --label / --add-label)"
        ),
    )
    _add_project_arg(t_upd)
    t_upd.add_argument("--id", required=True, dest="task_id", help="target task ID to update")
    t_upd.add_argument("--title", help="new task title")
    t_upd.add_argument("--priority", type=int, help="new priority 0..10000 (smaller = higher priority; P0=10, P1=30, P2=60)")
    t_upd.add_argument(
        "--track",
        choices=TASK_TRACK_CHOICES,
        default=None,
        help="incrementally set Goal Catalog track (bug|roadmap|chore|post-gate|gate), preserving category & other labels",
    )
    t_upd.add_argument("--depends-on", action="extend", nargs="+", default=None, help="replace prerequisite task IDs (use --clear-depends-on to clear)")
    register_dependency_handoff(t_upd)
    register_typed_dependency_args(t_upd, is_update=True)
    t_upd.add_argument("--clear-depends-on", action="store_true", help="remove all prerequisite dependencies")
    t_upd.add_argument(
        "--allow-orphan-gate",
        action="store_true",
        help="allow removing depends_on edges even if an active gate-labeled prerequisite becomes detached from Goal Catalog",
    )
    t_upd.add_argument("--paths", action="extend", nargs="+", default=None, help="replace the task path plan (use --clear-paths to clear)")
    t_upd.add_argument("--clear-paths", action="store_true", help="clear the task path plan")
    t_upd.add_argument("--ac", action="extend", nargs="+", default=None, help="replace acceptance criteria list (use --clear-ac to clear)")
    t_upd.add_argument("--clear-ac", action="store_true", help="clear all acceptance criteria")
    t_upd.add_argument(
        "--exploratory-ac",
        dest="exploratory_ac",
        action="extend",
        nargs="+",
        default=None,
        help="replace exploratory/discovery criteria list (use --clear-exploratory-ac to clear)",
    )
    t_upd.add_argument("--clear-exploratory-ac", dest="clear_exploratory_ac", action="store_true", help="clear all exploratory/discovery criteria")
    t_upd.add_argument("--description", default=None, help="replace Markdown task description")
    t_upd.add_argument("--description-file", type=Path, default=None, help="read updated Markdown description from file")
    t_upd.add_argument("--clear-description", action="store_true", help="clear Markdown description")
    t_upd.add_argument(
        "--label",
        dest="labels",
        action="append",
        default=None,
        help="REPLACE ALL task labels (repeatable or comma-separated; prefer --add-label/--remove-label/--track for incremental edits)",
    )
    t_upd.add_argument("--add-label", dest="add_labels", action="append", help="incrementally add label(s) without removing existing labels")
    t_upd.add_argument("--remove-label", dest="remove_labels", action="append", help="incrementally remove label(s) while keeping others")
    t_upd.add_argument(
        "--highlight",
        nargs="?",
        const="",
        default=None,
        metavar="LABEL",
        help="incrementally highlight this task in the DAG view (optionally with a short badge label; replaces prior dag:highlight* labels)",
    )
    t_upd.add_argument(
        "--unhighlight",
        action="store_true",
        help="incrementally remove any dag:highlight* label from this task",
    )
    t_upd.add_argument("--expected-description-cas-sha256", help="optional optimistic concurrency guard for description CAS sha256")
    t_upd.add_argument("--clear-labels", action="store_true", help="remove all labels")
    t_upd.add_argument("--max-auto-retries", type=int, help="maximum automatic retry attempts (0..50)")
    t_upd.add_argument("--reason", help="audit reason explaining this task update")
    t_upd.add_argument("--sync-github", action="store_true", help="push updated fields back to linked GitHub Issue")

    t_list = p_task_sub.add_parser("list")
    _add_project_arg(t_list)
    t_list.add_argument("--state", type=_task_state, choices=TASK_STATES, help="task lifecycle state (filter the TaskBoard rework view)")
    t_list.add_argument("--label", dest="match_labels", action="append", default=[], help="only include tasks having label")
    t_list.add_argument("--exclude-label", dest="avoid_labels", action="append", default=[], help="exclude tasks having label")
    output_views.add_task_list_args(t_list)

    t_con = p_task_sub.add_parser("consolidate", help="group compatible ready tasks under umbrella tasks")
    _add_project_arg(t_con)
    t_con.add_argument("--tasks", action="append", help="task IDs (comma-separated or repeatable)")
    t_con.add_argument("--max-paths", type=int, help="maximum paths per group (project default: 6)")
    t_con.add_argument("--max-domains", type=int, default=2)
    t_con.add_argument("--max-items", type=int, default=12)
    t_con.add_argument("--min-group-size", type=int, default=2)
    t_con.add_argument("--dry-run", action="store_true", help="preview groups without creating tasks")

    t_note = p_task_sub.add_parser("note", help="append a worklog entry to a task")
    _add_project_arg(t_note)
    t_note.add_argument("--id", dest="task_id", required=True)
    note_source = t_note.add_mutually_exclusive_group(required=True)
    note_source.add_argument("--text", help="worklog text")
    note_source.add_argument("--file", type=Path, help="read worklog text from a UTF-8 file")
    t_note.add_argument("--kind", default="note")
    output_views.add_raw_args(p_status, p_land, t_add, t_show, t_upd, t_note)

    register_selection_commands(p_task_sub, _add_project_arg)

    register_wait(p_task_sub, _add_project_arg, task=True)
    t_ctx = p_task_sub.add_parser(
        "context", help="read author context and bind an active claim to a matching local worktree",
        description="Read author context. This can write a local worktree binding and, when author lesson injection "
                    "is enabled for active work, record an injection receipt on Core.",
    )
    _add_project_arg(t_ctx)
    t_ctx.add_argument("--id", required=True, dest="task_id")
    t_ctx.add_argument("--bind", action="store_true", help="bind the active claim to this checkout")
    t_ctx.add_argument("--full", action="store_true", help="extend the author packet with raw notes, issue body and rework metadata")

    t_ctx.add_argument("--worktree", type=Path, help="checkout in which to bind the active claim")
    _register_task_claim(p_task_sub)

    t_hb = p_task_sub.add_parser("heartbeat", help="renew claim lease for an active claimed task")
    _add_project_arg(t_hb)
    t_hb.add_argument("--id", required=True, dest="task_id")
    t_hb.add_argument("--claim-token", required=True, dest="claim_token")
    t_hb.add_argument("--lease-seconds", type=float, default=3600.0)

    t_ack = p_task_sub.add_parser("ack", help="explicitly acknowledge current task spec_rev for an active claim")
    _add_project_arg(t_ack)
    t_ack.add_argument("--id", required=True, dest="task_id")
    t_ack.add_argument("--rev", required=True, type=int, dest="expected_rev", help="exact spec_rev read from `dcp task context`")
    t_ack.add_argument("--claim-token", dest="claim_token", default=None, help="claim token (auto-read from local worktree claim file when omitted)")

    t_rel = p_task_sub.add_parser("release-paths", help="release reservations while preserving the task plan")
    _add_project_arg(t_rel)
    t_rel.add_argument("--id", required=True, dest="task_id")
    t_rel.add_argument("--paths", action="extend", nargs="+", required=True, help="reserved repository paths to release")
    t_rel.add_argument("--claim-token", dest="claim_token", default=None, help="claim token (auto-read from local worktree claim file when omitted)")
    t_rel.add_argument("--reason", default=None, help="optional audit reason")

    t_done = p_task_sub.add_parser("complete")
    _add_project_arg(t_done)
    t_done.add_argument("--id", required=True, dest="task_id")
    t_done.add_argument("--claim-token", dest="claim_token")
    t_done.add_argument("--sync-github", action="store_true")

    t_cancel = p_task_sub.add_parser("cancel", help="cancel a non-terminal task")
    _add_project_arg(t_cancel)
    t_cancel.add_argument("--id", required=True, dest="task_id")
    t_cancel.add_argument("--reason")
    t_cancel.add_argument("--claim-token")

    t_req = p_task_sub.add_parser("requeue", help="release leases and return escalated/claimed/blocked task to ready")
    _add_project_arg(t_req)
    t_req.add_argument("--id", required=True, dest="task_id")
    t_req.add_argument("--claim-token", dest="claim_token")
    t_req.add_argument("--note")
    t_req.add_argument(
        "--allow-bypass-arbitration",
        action="store_true",
        help="explicitly bypass pending rework_arbitration escalation while preserving locked findings",
    )

    t_blk = p_task_sub.add_parser("block", help="mark a pending/ready/claimed task blocked on an external condition")
    _add_project_arg(t_blk)
    t_blk.add_argument("--id", required=True, dest="task_id")
    t_blk.add_argument("--reason", required=True, help="external blocker and recovery condition")
    t_blk.add_argument(
        "--kind",
        dest="block_kind",
        choices=BLOCK_KINDS,
        default=DEFAULT_BLOCK_KIND,
        help=f"blocked category (default: {DEFAULT_BLOCK_KIND})",
    )
    t_blk.add_argument("--defer-hours", type=float, help="optional hours until automatic wakeup")
    t_blk.add_argument("--claim-token", dest="claim_token")

    t_ublk = p_task_sub.add_parser("unblock", help="return a blocked task to ready/pending without resetting failure_count")
    _add_project_arg(t_ublk)
    t_ublk.add_argument("--id", required=True, dest="task_id")
    t_ublk.add_argument("--note")

    t_esc = p_task_sub.add_parser("escalate", help="escalate a non-terminal task to the human decision inbox")
    _add_project_arg(t_esc)
    t_esc.add_argument("--id", required=True, dest="task_id")
    t_esc.add_argument("--reason", required=True, help="concise reason explaining why human decision is required")
    t_esc.add_argument(
        "--kind",
        dest="escalation_kind",
        choices=tuple(k for k in ESCALATION_KINDS if k not in SERVER_ONLY_ESCALATION_KINDS),
        default=DEFAULT_ESCALATION_KIND,
        help=f"escalation kind (default: {DEFAULT_ESCALATION_KIND})",
    )
    t_esc.add_argument("--question", default=None, help="concise decision question (combine with repeatable --option)")
    t_esc.add_argument(
        "--option",
        dest="options",
        action="append",
        default=[],
        help="decision option in short syntax 'label::action::detail' (prefix '*' or append '::recommended' to mark recommended)",
    )
    t_esc.add_argument("--questions-json", dest="questions_json", default=None, help="structured questions JSON array (or @file)")
    t_esc.add_argument("--claim-token", dest="claim_token", default=None, help="optional claim token fencing active claim")
    t_esc.add_argument("--no-replace-decision", dest="no_replace_decision", action="store_true", help="reject if an open decision already exists")
    t_esc.add_argument(
        "--harness",
        default=None,
        metavar="HARNESS",
        help=(
            f"escalating agent harness (defaults to DCP_HARNESS or active session env; "
            "required when multiple session env vars are present)"
        ),
    )
    t_esc.add_argument(
        "--session",
        default=None,
        metavar="SESSION_ID",
        help="explicit escalating session/thread ID (auto-detected from active session env when omitted)",
    )
    t_esc.add_argument(
        "--session-label",
        dest="session_label",
        default=None,
        metavar="LABEL",
        help="optional human-readable label for the escalating session or automation (<= 120 chars)",
    )

    t_ew = p_task_sub.add_parser("evidence-wait", help="record post-landing runtime evidence wait without holding code leases")
    _add_project_arg(t_ew)
    t_ew.add_argument("--id", required=True, dest="task_id")
    t_ew.add_argument("--reason", required=True, help="runtime evidence awaited after code landing")
    t_ew.add_argument("--commit", dest="commit_sha", default=None, help="optional landed commit SHA to verify against")
    t_ew.add_argument("--earliest-check-at", dest="earliest_check_at", type=float, default=None, help="optional Unix timestamp for earliest check")
    t_ew.add_argument("--evidence-ref", dest="evidence_refs", action="append", default=[], help="evidence artifact/log reference (repeatable or comma-separated)")

    t_reb = p_task_sub.add_parser("rebuttal", help="attach structured counter-evidence for a locked acceptance finding")
    _add_project_arg(t_reb)
    t_reb.add_argument("--id", required=True, dest="task_id")
    t_reb.add_argument("--finding-id", dest="finding_id", required=True, help="finding_id being rebutted")
    t_reb.add_argument("--commit", dest="commit_sha", required=True, help="candidate commit SHA that the evidence applies to")
    t_reb.add_argument("--evidence", required=True, help="verifiable counter-evidence text, JSON, or @file")
    t_reb.add_argument("--summary", default="", help="optional short summary of the rebuttal")

    t_sync = p_task_sub.add_parser("sync-github", help="pull GitHub Issues into TaskBoard")
    _add_project_arg(t_sync)
    t_sync.add_argument("--state", choices=("open", "closed", "all"), default="open")
    t_sync.add_argument("--label", dest="labels", action="append", default=[])

    t_prog = p_task_sub.add_parser("progress", help="auto-generated read-only progress summary")
    _add_project_arg(t_prog)

    # 7. recover
    p_rec = sub.add_parser("recover", help="lease expiry, uncertain CAS resolution & storage prune")
    p_rec_sub = p_rec.add_subparsers(dest="action", required=True)
    p_exp = p_rec_sub.add_parser("expire-leases", help="expire leases in the local state database")
    add_runtime_storage_args(p_exp, suppress_defaults=True)
    p_res = p_rec_sub.add_parser("resolve", description="After checking the operation receipt and external side effects, settle the operation at its observed version.")
    _add_project_arg(p_res)
    p_res.add_argument("--operation", required=True)
    p_res.add_argument("--version", type=int, required=True)
    p_res.add_argument("--outcome", choices=("succeeded", "failed", "cancelled", "queued"), required=True)
    p_res.add_argument("--evidence", default="{}")
    p_prune = p_rec_sub.add_parser("prune", help="prune local terminal records, storage and Git refs")
    p_prune.add_argument("--older-than-days", type=float, default=14.0)
    p_prune.add_argument("--cas-max-mb", type=float, default=2048.0)
    add_runtime_storage_args(p_prune, suppress_defaults=True)

    # 8. serve
    p_srv = sub.add_parser("serve", help="run the authenticated HTTP API & TaskBoard Web UI")
    p_srv.add_argument(
        "--verify-container-user",
        type=parse_container_user,
        metavar="UID:GID",
        help="numeric user and group for verification containers (default: service UID:GID)",
    )
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8780)
    p_srv.add_argument("--auth-config", type=Path)
    p_srv.add_argument("--trusted-proxy-config", type=Path, help="Trusted proxy and portal JSON/TOML settings")
    p_srv.add_argument("--webhook-secrets-config", type=Path, help="GitHub webhook secrets JSON/TOML (overrides DCP_WEBHOOK_SECRETS_JSON)")
    p_srv.add_argument("--workers", type=int, default=4, help="embedded worker threads (0..16)")
    add_runtime_storage_args(p_srv, include_warm_pool=True, suppress_defaults=True)
    _add_verify_capacity_args(p_srv)
    p_srv.add_argument(
        "--log-file",
        default=os.environ.get("DCP_LOG_FILE") or None,
        help="optional rotating log file path for server & HTTP access logs (env DCP_LOG_FILE)",
    )
    p_srv.add_argument(
        "--log-max-bytes",
        type=int,
        default=DEFAULT_LOG_MAX_BYTES,
        help=f"max bytes per rotating server log file (default: {DEFAULT_LOG_MAX_BYTES})",
    )
    p_srv.add_argument(
        "--log-backup-count",
        type=int,
        default=DEFAULT_LOG_BACKUP_COUNT,
        help=f"number of rotated server log backups to retain (default: {DEFAULT_LOG_BACKUP_COUNT})",
    )

    # 9. worker & runner
    p_wrk = sub.add_parser("worker", help="run local background worker pool")
    p_wrk.add_argument("--once", action="store_true")
    p_wrk.add_argument("--workers", type=int, default=4)
    p_wrk.add_argument("--poll-seconds", type=float, default=0.5)
    add_runtime_storage_args(p_wrk, include_warm_pool=True, suppress_defaults=True)

    p_run = sub.add_parser("runner", help="run cross-host pull runner against a remote Core")
    p_run.add_argument("--runner-id", default=f"runner-{os.uname().nodename}")
    p_run.add_argument("--workspace-root", type=Path, default=Path.home() / ".local/state/dcp/runner")
    add_runtime_storage_args(p_run, include_workspace_dir=False, suppress_defaults=True)
    _add_verify_capacity_args(p_run)
    p_run.add_argument("--project")
    p_run.add_argument("--once", action="store_true")
    p_run.add_argument("--poll-seconds", type=float, default=1.0)

    # 10. acceptance
    p_acc = sub.add_parser("acceptance", help="independent multi-model batch acceptance review")
    p_acc_sub = p_acc.add_subparsers(dest="action", required=True)
    reconcile = p_acc_sub.add_parser("reconcile", help="reconcile the project goal catalog")
    _add_project_arg(reconcile)
    reconcile.add_argument("--auto-calibrate-premature-done", action="store_true")
    a_st = p_acc_sub.add_parser("status", help="show current awaiting batch count, 6h fallback & reviewer profiles")
    _add_project_arg(a_st)
    pre_status = p_acc_sub.add_parser("pre-land-status", help="show candidate reviews and pull queue")
    _add_project_arg(pre_status)
    pre_status.add_argument("--limit", type=int, default=50)
    pre_status.add_argument("--window-hours", type=float, help="recent review window in hours (server default: 2)")
    pre_purge = p_acc_sub.add_parser("pre-land-purge", help="purge stale candidate reviews")
    _add_project_arg(pre_purge)
    pre_purge.add_argument("--include-stale-base", action="store_true")
    pre_worker = p_acc_sub.add_parser("pre-land-worker", help="claim and review queued candidates")
    _add_project_arg(pre_worker)
    pre_worker.add_argument("--workdir", type=Path, required=True)
    pre_worker.add_argument("--worker-id", default=f"{socket.gethostname()}-{os.getpid()}")
    count = pre_worker.add_mutually_exclusive_group()
    count.add_argument("--once", action="store_true", help="process at most one job (default)")
    count.add_argument("--drain", action="store_true", help="process available jobs up to --max-jobs")
    pre_worker.add_argument("--max-jobs", type=int, default=4)
    pre_worker.add_argument("--concurrency", type=int, default=1, help="parallel review slots for --drain (1-8)")
    pre_worker.add_argument("--lease-seconds", type=float, default=600)
    pre_worker.add_argument("--heartbeat-seconds", type=float, default=45)
    a_rev = p_acc_sub.add_parser("review-batch", help="run read-only parallel reviewers and settle batch verdicts")
    _add_project_arg(a_rev)
    a_rev.add_argument("--execution-mode", choices=("parallel", "escalating"), help="override reviewer scheduling policy")
    a_rev.add_argument("--single-reviewer-lightweight", action="store_true", help="use one reviewer for eligible lightweight tasks")
    a_rev.add_argument("--precompute-diff-chars", type=int, help="character budget for the precomputed diff")
    a_rev.add_argument("--reviewers", help="comma-separated reviewer profile IDs (defaults to project policy)")
    a_rev.add_argument("--tasks", help="optional comma-separated subset of awaiting task IDs to review")
    a_rev.add_argument("--max-tasks", type=int, help="max tasks per review batch (defaults to policy batch_size)")
    a_rev.add_argument("--max-workers", type=int, help="max concurrent reviewer subprocesses (defaults to policy max_workers)")
    a_rev.add_argument("--no-coalesce", action="store_true", help="disable smart multi-task cohort coalescing")
    a_rev.add_argument("--coalesce-max-tasks", type=int, help="max tasks per merged review cohort (defaults to policy)")
    a_rev.add_argument("--transient-retries", type=int, help="max short-backoff in-slot retries on transient errors")
    a_rev.add_argument("--no-resume", action="store_true", help="ignore local resume checkpoints and run fresh")
    a_rev.add_argument("--checkpoint-dir", type=Path, help="override local acceptance checkpoint directory")
    a_rev.add_argument("--drain", action="store_true", help="continuously run batches until backlog no longer triggers or --max-batches is reached")
    a_rev.add_argument("--max-batches", type=int, default=5, help="max consecutive batches when --drain is set (default: 5)")
    a_rev.add_argument("--no-incremental-settle", action="store_true", help="settle all tasks together at batch end instead of per-task as each completes")
    a_rev.add_argument("--workdir", type=Path, help="local git repository checkout to audit (defaults to CWD)")
    a_rev.add_argument("--force", action="store_true", help="run even if batch_size / max_wait_hours threshold is not yet met")
    a_rev.add_argument("--dry-run", action="store_true", help="merge and print verdicts without settling server state")
    a_rev.add_argument("--no-auto-award", action="store_true", help="do not auto-commit acceptance catalog score awards")
    a_rev.add_argument("--skip-commit-check", action="store_true", help="skip checking that task commits exist in workdir")
    a_awd = p_acc_sub.add_parser(
        "award",
        help="award specific verified acceptance catalog nodes without closing tasks that still have other pending nodes",
    )
    _add_project_arg(a_awd)
    a_awd.add_argument("--nodes", required=True, help="comma-separated catalog node codes or IDs (e.g. OPS-02,OPS-03)")
    a_awd.add_argument("--evidence", default="", help="shared acceptance evidence summary (or fallback when --evidence-file is set)")
    a_awd.add_argument("--evidence-file", type=Path, help="optional JSON file mapping node ID/code to per-node evidence summary")
    a_awd.add_argument("--actor", default="dcp-operator-signoff", help="git commit author identity (default: dcp-operator-signoff)")
    a_awd.add_argument("--sync-github", action="store_true", help="also close GitHub issues for tasks auto-promoted to done")

    # 11. mirror
    p_mir = sub.add_parser("mirror", help="manage local clean main mirrors and background fast-forward sync")
    p_mir_sub = p_mir.add_subparsers(dest="action", required=True)
    m_sync = p_mir_sub.add_parser("sync", help="safely fast-forward clean local main mirror(s) and prune dead worktrees")
    m_sync.add_argument("--project", default=None, help="sync only this registered project ID")
    m_sync.add_argument("--all", dest="sync_all", action="store_true", help="sync all registered mirrors (default)")
    m_sync.add_argument("--quiet", action="store_true", help="suppress JSON stdout output (ideal for daemons)")
    m_sync.add_argument("--wait-op", dest="wait_op", default=None, help="optional operation ID to wait for before syncing")
    m_sync.add_argument("--wait-timeout", type=float, default=300.0, help="max seconds to wait for --wait-op (default: 300)")
    m_sync.add_argument("--mirrors-file", type=Path, default=None, help="override local_mirrors.json registry path")
    from .worktree_gc import add_mirror_sync_gc_options
    add_mirror_sync_gc_options(m_sync)

    m_list = p_mir_sub.add_parser("list", help="list registered local mirrors and live freshness status")
    m_list.add_argument("--mirrors-file", type=Path, default=None, help="override local_mirrors.json registry path")

    m_reg = p_mir_sub.add_parser("register", help="register or update a local checkout in local_mirrors.json")
    _add_project_arg(m_reg)
    m_reg.add_argument("--path", type=Path, default=None, help="mirror repository path (defaults to git root or CWD)")
    m_reg.add_argument("--canonical-remote", default=None, help="canonical git remote name (auto-detected when omitted)")
    m_reg.add_argument("--main-branch", default=None, help="main branch name (defaults to .dcp.toml or 'main')")
    m_reg.add_argument("--guard-file", dest="guard_files", action="append", default=None, help="guarded file path (repeatable)")
    m_reg.add_argument("--behind-warn-commits", type=int, default=None, help="commit lag warning threshold")
    m_reg.add_argument("--no-auto-ff-mirror", action="store_true", help="register mirror with auto_ff_mirror=false")
    m_reg.add_argument("--mirrors-file", type=Path, default=None, help="override local_mirrors.json registry path")

    m_unreg = p_mir_sub.add_parser("unregister", help="remove a project from local_mirrors.json")
    m_unreg.add_argument("--project", required=True, help="project ID to unregister")
    m_unreg.add_argument("--mirrors-file", type=Path, default=None, help="override local_mirrors.json registry path")

    m_inst = p_mir_sub.add_parser(
        "install-daemon",
        help="install single unified local mirror-sync daemon (macOS launchd / Linux systemd --user)",
    )
    m_inst.add_argument(
        "--interval",
        type=int,
        default=DEFAULT_DAEMON_INTERVAL_SECONDS,
        help=f"sync interval in seconds (default: {DEFAULT_DAEMON_INTERVAL_SECONDS})",
    )
    m_inst.add_argument("--dcp-bin", default=None, help="explicit path to dcp executable")
    m_inst.add_argument("--dry-run", action="store_true", help="print target unit/plist metadata without writing")
    m_inst.add_argument("--no-load", action="store_true", help="write daemon file without invoking launchctl/systemctl")

    m_uninst = p_mir_sub.add_parser("uninstall-daemon", help="uninstall the local mirror-sync daemon")
    m_uninst.add_argument("--no-unload", action="store_true", help="remove daemon file without invoking launchctl/systemctl")
    from .daemon_mirror import register_mirror_gc_subcommand
    register_mirror_gc_subcommand(p_mir_sub)

    # 12. hook
    p_hook = sub.add_parser("hook", help="manage cross-host 5-event compaction-guard and task-watch hooks")
    p_hook_sub = p_hook.add_subparsers(dest="action", required=True)
    h_ss = p_hook_sub.add_parser("session-start", help="read-only SessionStart/SubagentStart guard (reads host JSON from stdin)")
    h_ss.add_argument("--host", default=None, help="host contract (auto-detected if omitted)")
    h_ss.add_argument("--mirrors-file", type=Path, default=None, help="override local_mirrors.json registry path")

    h_pc = p_hook_sub.add_parser("post-compact", help="record compaction watermark for runtime guard re-injection")
    h_pc.add_argument("--host", default=None, help="host contract (auto-detected if omitted)")

    h_gw = p_hook_sub.add_parser("guard-watch", help="zero-network UserPromptSubmit/PreToolUse guard re-injection")
    h_gw.add_argument("--host", default=None, help="host contract (auto-detected if omitted)")
    h_gw.add_argument("--mirrors-file", type=Path, default=None, help="override local_mirrors.json registry path")
    h_gw.add_argument("--cache-seconds", type=float, default=None, help="optional local check cache seconds")

    for action in ("task-watch", "coord-watch"):
        add_watch_options(p_hook_sub.add_parser(action, help=f"run the {action} hook"), action)

    h_inst = p_hook_sub.add_parser("install", help="idempotently install 5-event compaction-guard and task-watch hooks (antigravity, codex, claude-code)")
    h_inst.add_argument("--hosts", default="antigravity,codex,claude-code", help="comma-separated registered hook hosts (default: antigravity,codex,claude-code)")
    h_inst.add_argument("--dcp-bin", default=None, help="explicit path to dcp executable")
    h_inst.add_argument("--antigravity-config", type=Path, default=None, help="override Antigravity hooks.json path")
    h_inst.add_argument("--codex-hooks-config", type=Path, default=None, help="override Codex hooks.json path")
    h_inst.add_argument("--codex-toml-config", type=Path, default=None, help="override Codex config.toml path (read-only)")
    h_inst.add_argument("--claude-config", type=Path, default=None, help="override Claude settings.json path")

    h_uninst = p_hook_sub.add_parser("uninstall", help="remove DCP 5-event compaction-guard and task-watch hooks from agent host configs")
    h_uninst.add_argument("--hosts", default="antigravity,codex,claude-code", help="comma-separated hosts to remove from (default: antigravity,codex,claude-code)")
    h_uninst.add_argument("--antigravity-config", type=Path, default=None)
    h_uninst.add_argument("--codex-hooks-config", type=Path, default=None)
    h_uninst.add_argument("--claude-config", type=Path, default=None)

    h_st = p_hook_sub.add_parser("status", aliases=["inspect"], help="read-only status of installed host hooks & Codex trust")
    h_st.add_argument("--antigravity-config", type=Path, default=None)
    h_st.add_argument("--codex-hooks-config", type=Path, default=None)
    h_st.add_argument("--codex-toml-config", type=Path, default=None)
    h_st.add_argument("--claude-config", type=Path, default=None)

    # 13. worktree
    p_wt = sub.add_parser("worktree", help="standard short-lived worktree creation and garbage collection")
    p_wt_sub = p_wt.add_subparsers(dest="action", required=True)
    wt_cr = p_wt_sub.add_parser("create", help="fetch latest canonical main and create an isolated worktree")
    wt_cr.add_argument("name", help="task ID or short worktree slug (e.g. CLI-48)")
    _add_project_arg(wt_cr)
    wt_cr.add_argument("--branch", default=None, help="branch name to create (default: dcp/<slug>)")
    _add_worktree_options(wt_cr, create=True)

    wt_gc = p_wt_sub.add_parser("gc", help="inspect local worktrees; --apply prunes metadata and removes eligible worktrees")
    from .worktree_gc import add_worktree_gc_options

    add_worktree_gc_options(wt_gc, default_stale_commits=DEFAULT_BEHIND_WARN_COMMITS)

    # 14. doctor
    p_doc = sub.add_parser("doctor", help="check whether this checkout can deliver")
    _add_project_arg(p_doc)
    p_doc.add_argument("--mirrors-file", type=Path, default=None, help="override local_mirrors.json registry path")
    p_doc.add_argument("--antigravity-config", type=Path, default=None)
    p_doc.add_argument("--codex-hooks-config", type=Path, default=None)
    p_doc.add_argument("--codex-toml-config", type=Path, default=None)
    p_doc.add_argument("--claude-config", type=Path, default=None)

    harness_cli.register(sub)
    agent_cli.register(sub)

    # 15. notify
    register_notify_commands(sub, _add_project_arg)
    register_coord_subcommands(sub, add_project_arg=_add_project_arg)
    register_failures_commands(sub, _add_project_arg)
    return parser


def _resolve_required_harness(args, registry):
    raw = args.harness if getattr(args, "harness", None) is not None else os.environ.get("DCP_HARNESS")
    val = str(raw or "").strip()
    if not val:
        raise ValidationError(
            f"--harness is required when claiming a task (or set DCP_HARNESS); "
            f"registered options: {', '.join(registry.list_harnesses())}"
        )
    return registry.for_identity(val).name


def _resolve_escalation_source(args, registry):
    return registry.detect_identity(os.environ, harness=args.harness, session=args.session, label=args.session_label)


def _read_optional_description(args: argparse.Namespace) -> str | None:
    raw_desc = getattr(args, "description", None)
    desc_file = getattr(args, "description_file", None)
    clear_desc = bool(getattr(args, "clear_description", False))
    if sum(bool(flag) for flag in (raw_desc is not None, desc_file is not None, clear_desc)) > 1:
        raise UsageError("cannot combine --description, --description-file, and --clear-description")
    if clear_desc:
        return ""
    if desc_file is not None:
        p = desc_file.expanduser()
        if not p.is_file():
            raise ControlPlaneError(f"description file not found: {p}")
        return p.read_text(encoding="utf-8")
    return str(raw_desc) if raw_desc is not None else None


_DAG_HIGHLIGHT_PREFIX = "dag:highlight"


def _format_dag_highlight_label(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if not cleaned:
        return _DAG_HIGHLIGHT_PREFIX
    if len(cleaned) > 32:
        raise ValidationError("--highlight label must be <= 32 characters")
    if any(ch in cleaned for ch in (",", "，", "\n", "\r")):
        raise ValidationError("--highlight label cannot contain commas or newlines")
    return f"{_DAG_HIGHLIGHT_PREFIX}:{cleaned}"


def _is_dag_highlight_label(label: str) -> bool:
    cf = str(label or "").strip().casefold()
    return cf == _DAG_HIGHLIGHT_PREFIX or cf.startswith(f"{_DAG_HIGHLIGHT_PREFIX}:")


def _build_task_update_payload(
    args: argparse.Namespace,
    *,
    existing_labels: list[str] | None = None,
) -> dict[str, Any]:
    for clear_attr, val_attr, flag_name in (
        ("clear_depends_on", "depends_on", "--depends-on"),
        ("clear_paths", "paths", "--paths"),
        ("clear_ac", "ac", "--ac"),
        ("clear_exploratory_ac", "exploratory_ac", "--exploratory-ac"),
        ("clear_labels", "labels", "--label"),
    ):
        if getattr(args, clear_attr, False) and getattr(args, val_attr, None) is not None:
            raise UsageError(f"cannot combine {flag_name} with --{clear_attr.replace('_', '-')}")

    raw_hl = getattr(args, "highlight", None)
    want_unhl = bool(getattr(args, "unhighlight", False))
    if raw_hl is not None and want_unhl:
        raise UsageError("cannot combine --highlight with --unhighlight")
    if want_unhl and getattr(args, "clear_labels", False):
        raise UsageError("cannot combine --unhighlight with --clear-labels")
    if raw_hl is not None and getattr(args, "clear_labels", False):
        raise UsageError("cannot combine --highlight with --clear-labels")

    payload: dict[str, Any] = {}
    if args.title is not None:
        payload["title"] = args.title
    if args.priority is not None:
        payload["priority"] = int(args.priority)
    for clear_attr, val_attr, key in (
        ("clear_depends_on", "depends_on", "depends_on"),
        ("clear_paths", "paths", "owned_paths"),
        ("clear_ac", "ac", "acceptance"),
        ("clear_exploratory_ac", "exploratory_ac", "exploratory_acceptance"),
    ):
        if getattr(args, clear_attr, False):
            payload[key] = []
        elif getattr(args, val_attr, None) is not None:
            values = getattr(args, val_attr)
            is_ac_list = key in ("acceptance", "exploratory_acceptance")
            payload[key] = list(values) if is_ac_list else _parse_csv_values(values)
            if not is_ac_list and not payload[key]:
                raise ValidationError(f"empty --{val_attr.replace('_', '-')}; use --{clear_attr.replace('_', '-')} to clear")
    desc_val = _read_optional_description(args)
    if desc_val is not None:
        payload["description"] = desc_val
    if getattr(args, "clear_labels", False):
        if getattr(args, "track", None) is not None:
            raise UsageError("cannot combine --track with --clear-labels")
        payload["labels"] = []
    elif getattr(args, "labels", None) is not None:
        payload["labels"] = _parse_csv_values(args.labels)
    if getattr(args, "max_auto_retries", None) is not None:
        payload["max_auto_retries"] = int(args.max_auto_retries)
    for key in ("add_labels", "remove_labels"):
        values = getattr(args, key, None)
        if values is not None:
            if "labels" in payload:
                raise UsageError("cannot combine label replacement with --add-label or --remove-label")
            payload[key] = _parse_csv_values(values)

    if raw_hl is not None or want_unhl:
        hl_label = _format_dag_highlight_label(raw_hl) if raw_hl is not None else None
        if "labels" in payload:
            filtered = [lbl for lbl in payload["labels"] if not _is_dag_highlight_label(lbl)]
            if hl_label is not None:
                filtered.append(hl_label)
            payload["labels"] = filtered
        else:
            cur_adds = list(payload.get("add_labels") or [])
            cur_rems = list(payload.get("remove_labels") or [])
            prior_hl = [lbl for lbl in (existing_labels or []) if _is_dag_highlight_label(lbl)]
            for old_lbl in prior_hl:
                if hl_label is not None and old_lbl.casefold() == hl_label.casefold():
                    continue
                if old_lbl not in cur_rems:
                    cur_rems.append(old_lbl)
            if hl_label is not None:
                if hl_label.casefold() not in {x.casefold() for x in cur_adds}:
                    cur_adds.append(hl_label)
            elif not cur_rems:
                cur_rems.append(_DAG_HIGHLIGHT_PREFIX)
            if cur_adds:
                payload["add_labels"] = cur_adds
            if cur_rems:
                payload["remove_labels"] = cur_rems

    raw_track = getattr(args, "track", None)
    if raw_track is not None:
        payload["track"] = str(raw_track).strip().lower()
    want_sync = bool(getattr(args, "sync_github", False))
    add_typed_dependency_fields(args, payload)
    add_dependency_handoff(args, payload)
    if not payload and not want_sync:
        raise UsageError(
            "at least one field (--title, --priority, --track, --depends-on/--clear-depends-on, "
            "--paths/--clear-paths, --ac/--clear-ac, --exploratory-ac/--clear-exploratory-ac, "
            "--description/--description-file/--clear-description, "
            "--label/--add-label/--remove-label/--clear-labels, --highlight/--unhighlight, --max-auto-retries, or --sync-github) is required"
        )
    if getattr(args, "expected_description_cas_sha256", None) is not None:
        payload["expected_description_cas_sha256"] = args.expected_description_cas_sha256
    if getattr(args, "reason", None) is not None:
        payload["reason"] = args.reason
    if want_sync:
        payload["sync_github"] = True
    if bool(getattr(args, "allow_orphan_gate", False)):
        payload["allow_orphan_gate"] = True
    return payload


def _build_award_payload(args: argparse.Namespace) -> dict[str, Any]:
    node_ids = [s.strip() for s in str(args.nodes or "").split(",") if s.strip()]
    if not node_ids:
        raise ControlPlaneError("--nodes must include at least one catalog node ID or code")
    payload: dict[str, Any] = {
        "node_ids": node_ids,
        "evidence": str(args.evidence or "").strip(),
        "actor": str(args.actor or "dcp-operator-signoff").strip(),
        **({"sync_github": True} if args.sync_github else {}),
    }
    if getattr(args, "evidence_file", None) is not None:
        raw = _load_json_flag_value("@" + str(args.evidence_file.expanduser()), "--evidence-file")
        if not isinstance(raw, dict):
            raise ControlPlaneError("--evidence-file must contain a JSON object mapping node_id to evidence string")
        payload["node_evidence"] = {
            str(k).strip(): str(v).strip() for k, v in raw.items() if str(k).strip() and str(v).strip()
        }
    return payload


def _build_local_app(args: argparse.Namespace) -> ControlPlaneApp:
    db = StateDB((args.db or _default_db_path()).expanduser())
    storage = resolve_runtime_storage(args, db.path)
    auth = Authenticator.from_dict(load_config_file(args.auth_config)) if getattr(args, "auth_config", None) else None
    proxy_access = TrustedProxyConfig.from_file(args.trusted_proxy_config) if getattr(args, "trusted_proxy_config", None) else None
    workspaces = WorkspaceManager(storage.workspace_dir, warm_pool_size=storage.warm_pool_size)
    capacity_gate = (
        _capacity_gate(args, db.path.parent, storage.workspace_dir, capacity_db_path=storage.capacity_db_path)
        if args.command in ("serve", "worker") else None
    )
    webhook_secrets = (load_webhook_secrets(getattr(args, "webhook_secrets_config", None))
                       if args.command == "serve" or getattr(args, "webhook_secrets_config", None) else None)
    return ControlPlaneApp(
        db, workspaces=workspaces, auth=auth, proxy_access=proxy_access, webhook_secrets=webhook_secrets,
        capacity_gate=capacity_gate, capacity_db_path=storage.capacity_db_path,
        docker_limits=DockerLimits(container_user=getattr(args, "verify_container_user", None)),
    )


def _parse_escalation_option(raw: str, idx: int) -> dict[str, Any] | str:
    text = str(raw or "").strip()
    if not text:
        raise ValidationError("--option must be non-empty")
    recommended = False
    if text.startswith("*"):
        recommended = True
        text = text[1:].strip()
    parts = [p.strip() for p in text.split("::")]
    if len(parts) == 1:
        label = parts[0]
        if label.lower().endswith("[recommended]"):
            recommended = True
            label = label[: -len("[recommended]")].strip()
        if recommended:
            return {"id": f"opt_{idx}", "label": label, "recommended": True}
        return label
    label = parts[0]
    if label.lower().endswith("[recommended]"):
        recommended = True
        label = label[: -len("[recommended]")].strip()
    if not label:
        raise ValidationError(f"invalid --option {raw!r}: label before '::' must be non-empty")
    action = parts[1].lower() if len(parts) >= 2 and parts[1] else ""
    detail_parts = parts[2:]
    if detail_parts and detail_parts[-1].lower() in ("recommended", "rec"):
        recommended = True
        detail_parts = detail_parts[:-1]
    detail = "::".join(detail_parts).strip()
    opt: dict[str, Any] = {"id": f"opt_{idx}", "label": label}
    if action:
        opt["action"] = action
    if detail:
        opt["detail"] = detail
    if recommended:
        opt["recommended"] = True
    return opt


def _parse_escalation_questions(args: argparse.Namespace) -> list[dict[str, Any]] | None:
    raw_json = getattr(args, "questions_json", None)
    raw_q = getattr(args, "question", None)
    raw_opts = list(getattr(args, "options", None) or ())
    if raw_json is not None and (raw_q is not None or raw_opts):
        raise ValidationError("cannot combine --questions-json with --question or --option")
    if raw_json is not None:
        parsed = _load_json_flag_value(raw_json, "--questions-json")
        if not isinstance(parsed, list):
            raise ValidationError("--questions-json must contain a JSON array")
        return parsed
    if raw_q is not None or raw_opts:
        q_text = str(raw_q or args.reason or "").strip()
        if not q_text:
            raise ValidationError("--question must be non-empty")
        q_obj: dict[str, Any] = {"id": "q1", "question": q_text, "multi_select": False}
        if raw_opts:
            q_obj["options"] = [_parse_escalation_option(o, i) for i, o in enumerate(raw_opts, 1)]
        return [q_obj]
    return None


def _load_rebuttal_evidence(raw: str) -> Any:
    text = str(raw or "").strip()
    if not text:
        raise ValidationError("--evidence must be non-empty")
    if text.startswith("@"):
        p = Path(text[1:]).expanduser()
        if not p.is_file():
            raise ValidationError(f"--evidence file not found: {p}")
        content = p.read_text(encoding="utf-8").strip()
        if content.startswith(("{", "[")):
            try:
                return json.loads(content)
            except json.JSONDecodeError:
                pass
        return content
    if text.startswith(("{", "[")):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
    return text


def _claim_task(pid: str, args: argparse.Namespace, client: CliClient) -> int:
    if (args.worktree_dir or args.no_fetch or args.no_hydrate or args.no_hooks or args.mirrors_file) and args.worktree is not True:
        raise UsageError("--worktree-dir, --no-fetch, --no-hydrate, --no-hooks and --mirrors-file require --worktree creation")
    registry = project_harness_registry(client, pid)
    harness = _resolve_required_harness(args, registry)
    if harness == "human" and args.worktree and not args.owner:
        args.owner = os.environ.get("USER") or _git_text(Path.cwd(), "config", "user.name").stdout.strip()
    claim_body: dict[str, Any] = {
        "owner_thread": registry.detect_identity(os.environ, harness=harness, session=args.owner, claim=True)[1],
        "harness": harness,
        "author_model": getattr(args, "author_model", None) or os.environ.get("DCP_AUTHOR_MODEL") or None,
    }
    if getattr(args, "lease_seconds", None) is not None:
        claim_body["lease_seconds"] = float(args.lease_seconds)
    exclusive = getattr(args, "exclusive_paths", None)
    if exclusive is not None:
        exclusive = list(normalize_owned_paths(_parse_csv_values(exclusive)))
        if not exclusive:
            raise UsageError("--exclusive-paths requires at least one path")
        # Old servers ignore unknown claim fields. Negotiate before any mutation.
        guide = client.request("GET", f"/v1/projects/{_q(pid)}/guide?compact=true")
        caps = guide.get("path_capabilities")
        if not isinstance(caps, dict) or caps.get("parallel_paths") is not True:
            raise UsageError("This project does not advertise parallel_paths. No claim was submitted.")
        if caps.get("exclusive_requests") is not True:
            raise UsageError("This service or project has no confirmed permission for exclusive requests. "
                             "No claim was submitted. For ordinary work, claim without a reservation.")
        claim_body["exclusive_paths"] = exclusive
    resp = client.request("POST", f"/v1/projects/{_q(pid)}/tasks/{_q(args.task_id)}/claim", claim_body)
    if not isinstance(resp.get("task"), dict) or not resp["task"].get("claim_token"):
        raise InvalidResponse("Claim receipt requires task.claim_token")
    if exclusive:
        task = resp["task"]
        context = task.get("context")
        held = task.get("reserved_paths")
        if (task.get("project_id") != pid or task.get("task_id") != args.task_id
                or not isinstance(context, dict) or context.get("claim_exclusive_paths") != exclusive
                or not isinstance(held, list) or not all(path in held for path in exclusive)):
            return emit_error(
                "exclusive_paths_unconfirmed", "The task was claimed but the receipt did not confirm "
                "the requested leases. Inspect the claim before editing or retrying.",
                next_action=task_command(args, pid, args.task_id, "show"),
                details={"claim_active": True, "requested_exclusive_paths": exclusive},
            )
        # Automatic worktree creation returns only a compact task identity.
        resp["exclusive_paths"] = exclusive
    if args.worktree is True:
        return local_delivery.claim_worktree(args, pid, resp, client, _emit)
    bound = bind_task_claim(pid, resp["task"], cwd=args.worktree, explicit=bool(args.worktree), claiming=True)
    resp["claim_bound"] = bool(bound)
    if bound:
        path_observation.refresh(client, pid, args.task_id, resp["task"]["claim_token"],
                                 resp.pop("path_observation", None), cwd=args.worktree, initialize=True)
    else:
        resp["next_action"] = task_command(args, pid, args.task_id, "context", "--bind")
    return _emit(output_views.format_task_mutation(resp, raw=output_views.is_raw(args)))


def _dispatch_task_command(pid: str, args: argparse.Namespace, client: CliClient) -> int:
    act = args.action
    if act == "consolidate":
        body = {key: getattr(args, key) for key in ("dry_run", "max_domains", "max_items", "min_group_size")}
        if args.max_paths is not None:
            body["max_paths"] = args.max_paths
        if args.tasks is not None:
            body["task_ids"] = _parse_csv_values(args.tasks)
        return _emit(client.request("POST", f"/v1/projects/{_q(pid)}/tasks/consolidate", body))
    if act == "note":
        text = args.text
        if args.file is not None:
            try:
                text = args.file.expanduser().read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                raise ValidationError(f"cannot read note file {args.file}: {exc}") from exc
        resp = client.request("POST", f"/v1/projects/{_q(pid)}/tasks/{_q(args.task_id)}/notes", {"text": text, "kind": args.kind})
        return _emit(output_views.format_task_mutation(resp, raw=output_views.is_raw(args)))
    if act == "decision":
        body = {}
        if args.decision_action:
            body["action"] = args.decision_action
        if getattr(args, "decision_id", None):
            body["decision_id"] = args.decision_id
        for key in ("commit_sha", "ttl_seconds"):
            if getattr(args, key, None) is not None:
                body[key] = getattr(args, key)
        if args.note:
            body["note"] = args.note
        if args.answers_json:
            answers = _load_json_flag_value(args.answers_json, "--answers-json")
            if not isinstance(answers, list):
                raise ValidationError("--answers-json must contain an array")
            body["answers"] = answers
        for raw in args.answer or ():
            answer = _load_json_flag_value(raw, "--answer")
            if not isinstance(answer, dict):
                raise ValidationError("--answer requires a JSON object")
            body.setdefault("answers", []).append(answer)
        if not body.get("action") and not body.get("answers"):
            raise ValidationError("decision requires --action, --answers or --answer")
        if getattr(args, "defer_hours", None) is not None:
            body["defer_seconds"] = float(args.defer_hours) * 3600.0
        if getattr(args, "block_kind", None) is not None:
            body["block_kind"] = args.block_kind
        return _emit(client.request("POST", f"/v1/projects/{_q(pid)}/tasks/{_q(args.task_id)}/decision", body))
    if act == "progress":
        return _emit(client.request("GET", f"/v1/projects/{_q(pid)}/progress"))
    if act == "show":
        resp = client.request("GET", f"/v1/projects/{_q(pid)}/tasks/{_q(args.task_id)}")
        return _emit(output_views.format_task_show(resp, raw=output_views.is_raw(args)))
    if act == "wait":
        result = wait_for_task(args, client, pid)
        if result["wait_status"] == "timeout":
            return emit_error("wait_timeout", "Timed out waiting for the task", retryable=True, details=result)
        return _emit(result)
    if act == "context":
        return _emit(local_delivery.author_context(args, pid, client))
    if act == "next":
        return _emit(client.request("GET", f"/v1/projects/{_q(pid)}/tasks/next?{urlencode(selection_query(args))}"))
    if act == "orchestrate":
        return _emit(client.request("GET", orchestration_url(pid, args)))
    if act == "list":
        q = {}
        if args.state:
            q["state"] = args.state
        for key, raw in (
            ("label", getattr(args, "match_labels", None)),
            ("exclude_label", getattr(args, "avoid_labels", None)),
        ):
            vals = _parse_csv_values(raw)
            if vals:
                q[key] = ",".join(vals)
        suffix = f"?{urlencode(q)}" if q else ""
        resp = client.request("GET", f"/v1/projects/{_q(pid)}/tasks{suffix}")
        return _emit(output_views.format_task_list(resp, query=args.query, limit=args.limit, raw=output_views.is_raw(args)))
    if act == "add":
        payload: dict[str, Any] = {
            "title": args.title,
            "priority": args.priority,
            "depends_on": _parse_csv_values(args.depends_on),
            "owned_paths": _parse_csv_values(args.paths),
            "acceptance": list(args.ac),
        }
        if getattr(args, "exploratory_ac", None):
            payload["exploratory_acceptance"] = list(args.exploratory_ac)
        add_typed_dependency_fields(args, payload)
        if args.task_id:
            payload["task_id"] = args.task_id
        desc_val = _read_optional_description(args)
        if desc_val is not None:
            payload["description"] = desc_val
        lbls = _parse_csv_values(getattr(args, "labels", None))
        raw_hl = getattr(args, "highlight", None)
        if raw_hl is not None:
            hl_label = _format_dag_highlight_label(raw_hl)
            lbls = [lbl for lbl in lbls if not _is_dag_highlight_label(lbl)]
            lbls.append(hl_label)
        if lbls:
            payload["labels"] = lbls
        raw_track = getattr(args, "track", None)
        if raw_track is not None:
            payload["track"] = str(raw_track).strip().lower()
        raw_blocked = getattr(args, "blocked_reason", None)
        if raw_blocked is not None:
            cleaned_blk = str(raw_blocked).strip()
            if not cleaned_blk:
                raise UsageError("--blocked-reason must be non-empty when provided")
            payload["blocked_reason"] = cleaned_blk
        raw_blk_kind = getattr(args, "block_kind", None)
        if raw_blk_kind is not None:
            if "blocked_reason" not in payload:
                raise UsageError("--block-kind requires --blocked-reason")
            payload["block_kind"] = raw_blk_kind
        raw_defer = getattr(args, "defer_hours", None)
        if raw_defer is not None:
            defer_h = float(raw_defer)
            if not math.isfinite(defer_h) or defer_h <= 0:
                raise UsageError("--defer-hours must be > 0")
            if "blocked_reason" not in payload:
                raise UsageError("--defer-hours requires --blocked-reason")
            payload["defer_seconds"] = defer_h * 3600.0
        want_sync_gh = bool(getattr(args, "sync_github", False))
        if want_sync_gh:
            payload["sync_github"] = True
        resp = client.request("POST", f"/v1/projects/{_q(pid)}/tasks", payload)
        return _emit(output_views.format_task_mutation(resp, raw=output_views.is_raw(args)))
    if act == "update":
        existing_labels: list[str] | None = None
        if (
            (getattr(args, "highlight", None) is not None or bool(getattr(args, "unhighlight", False)))
            and getattr(args, "labels", None) is None
            and not getattr(args, "clear_labels", False)
        ):
            cur_resp = client.request("GET", f"/v1/projects/{_q(pid)}/tasks/{_q(args.task_id)}")
            cur_task = cur_resp.get("task") if isinstance(cur_resp, dict) and isinstance(cur_resp.get("task"), dict) else cur_resp
            if isinstance(cur_task, dict):
                cur_ctx = cur_task.get("context") if isinstance(cur_task.get("context"), dict) else {}
                raw_cur_lbls = list(cur_task.get("labels") or ()) + list(cur_ctx.get("labels") or ())
                existing_labels = [str(x).strip() for x in raw_cur_lbls if isinstance(x, str) and str(x).strip()]
        resp = client.request("PATCH", f"/v1/projects/{_q(pid)}/tasks/{_q(args.task_id)}", _build_task_update_payload(args, existing_labels=existing_labels))
        return _emit(output_views.format_task_mutation(resp, raw=output_views.is_raw(args)))
    if act == "claim":
        return _claim_task(pid, args, client)
    if act == "heartbeat":
        resp = client.request("POST", f"/v1/projects/{_q(pid)}/tasks/{_q(args.task_id)}/heartbeat",
                              {"claim_token": args.claim_token, "lease_seconds": float(args.lease_seconds)})
        if resp.get("spec_changed"):
            resp["next_action"] = ack_command(args, pid, args.task_id, resp["spec_rev"], args.claim_token)
        if hint := path_observation.refresh(client, pid, args.task_id, args.claim_token, resp.pop("path_observation", None)):
            resp["path_advisory"] = hint
        return _emit(output_views.format_task_mutation(resp, raw=output_views.is_raw(args)))
    if act == "ack":
        ct = str(getattr(args, "claim_token", None) or "").strip()
        if not ct:
            local_cl = read_local_claim_state()
            if local_cl and local_cl.get("project_id") == pid and local_cl.get("task_id") == args.task_id:
                ct = str(local_cl.get("claim_token") or "").strip()
        if not ct:
            raise ValidationError("--claim-token is required (no matching local claim file found)")
        resp = client.request(
            "POST",
            f"/v1/projects/{_q(pid)}/tasks/{_q(args.task_id)}/ack-spec",
            {"claim_token": ct, "expected_rev": int(args.expected_rev)},
        )
        update_local_claim_ack_rev(pid, args.task_id, int(args.expected_rev), claim_token=ct)
        return _emit(output_views.format_task_mutation(resp, raw=output_views.is_raw(args)))
    if act == "release-paths":
        ct = str(getattr(args, "claim_token", None) or "").strip()
        if not ct:
            local_cl = read_local_claim_state()
            if local_cl and local_cl.get("project_id") == pid and local_cl.get("task_id") == args.task_id:
                ct = str(local_cl.get("claim_token") or "").strip()
        if not ct:
            raise ValidationError("--claim-token is required (no matching local claim file found)")
        rel_paths = _parse_csv_values(args.paths)
        resp = client.request(
            "POST",
            f"/v1/projects/{_q(pid)}/tasks/{_q(args.task_id)}/release-paths",
            {"claim_token": ct, "paths": rel_paths, "reason": getattr(args, "reason", None)},
        )
        if isinstance(resp, dict) and isinstance(resp.get("acked_spec_rev"), int):
            update_local_claim_ack_rev(pid, args.task_id, int(resp["acked_spec_rev"]), claim_token=ct)
        return _emit(output_views.format_task_mutation(resp, raw=output_views.is_raw(args)))
    if act == "complete":
        payload = {"claim_token": args.claim_token}
        if args.sync_github:
            payload["sync_github"] = True
        return _emit(
            client.request(
                "POST",
                f"/v1/projects/{_q(pid)}/tasks/{_q(args.task_id)}/complete",
                payload,
            ),
        )
    if act == "cancel":
        return _emit(
            client.request("POST", f"/v1/projects/{_q(pid)}/tasks/{_q(args.task_id)}/cancel",
                           {"reason": args.reason, "claim_token": args.claim_token}),
        )
    if act == "requeue":
        return _emit(
            client.request(
                "POST",
                f"/v1/projects/{_q(pid)}/tasks/{_q(args.task_id)}/requeue",
                {
                    "note": args.note,
                    "claim_token": getattr(args, "claim_token", None),
                    "allow_bypass_arbitration": bool(getattr(args, "allow_bypass_arbitration", False)),
                },
            ),
        )
    if act == "block":
        blk_body: dict[str, Any] = {
            "reason": args.reason,
            "block_kind": getattr(args, "block_kind", DEFAULT_BLOCK_KIND) or DEFAULT_BLOCK_KIND,
            "claim_token": getattr(args, "claim_token", None),
        }
        if getattr(args, "defer_hours", None) is not None:
            blk_body["defer_seconds"] = float(args.defer_hours) * 3600.0
        return _emit(
            client.request("POST", f"/v1/projects/{_q(pid)}/tasks/{_q(args.task_id)}/block", blk_body),
        )
    if act == "unblock":
        return _emit(
            client.request("POST", f"/v1/projects/{_q(pid)}/tasks/{_q(args.task_id)}/unblock", {"note": args.note}),
        )
    if act == "escalate":
        src_harness, src_session, src_label = _resolve_escalation_source(args, project_harness_registry(client, pid))
        esc_body: dict[str, Any] = {
            "reason": args.reason,
            "escalation_kind": getattr(args, "escalation_kind", DEFAULT_ESCALATION_KIND) or DEFAULT_ESCALATION_KIND,
            "allow_replace_decision": not bool(getattr(args, "no_replace_decision", False)),
        }
        if src_harness:
            esc_body["source_harness"] = src_harness
        if src_session:
            esc_body["source_session_id"] = src_session
        if src_label:
            esc_body["source_session_label"] = src_label
        questions = _parse_escalation_questions(args)
        if questions is not None:
            esc_body["questions"] = questions
        if getattr(args, "claim_token", None):
            esc_body["claim_token"] = args.claim_token
        return _emit(
            client.request("POST", f"/v1/projects/{_q(pid)}/tasks/{_q(args.task_id)}/escalate", esc_body),
        )
    if act == "evidence-wait":
        ew_body: dict[str, Any] = {
            "reason": args.reason,
            "evidence_refs": _parse_csv_values(getattr(args, "evidence_refs", None)),
        }
        if getattr(args, "commit_sha", None):
            ew_body["commit_sha"] = args.commit_sha
        if getattr(args, "earliest_check_at", None) is not None:
            ew_body["earliest_check_at"] = float(args.earliest_check_at)
        return _emit(
            client.request("POST", f"/v1/projects/{_q(pid)}/tasks/{_q(args.task_id)}/evidence-wait", ew_body),
        )
    if act == "rebuttal":
        reb_body: dict[str, Any] = {
            "finding_id": args.finding_id,
            "commit_sha": args.commit_sha,
            "evidence": _load_rebuttal_evidence(args.evidence),
            "summary": str(getattr(args, "summary", "") or ""),
        }
        return _emit(
            client.request("POST", f"/v1/projects/{_q(pid)}/tasks/{_q(args.task_id)}/rebuttals", reb_body),
        )
    if act == "sync-github":
        return _emit(
            client.request("POST", f"/v1/projects/{_q(pid)}/tasks/sync-github", {"state": args.state, "labels": _parse_csv_values(args.labels)}),
        )
    return 0


def _review_pulled_candidate(workdir, claim, git_lock=None, *, cancel):
    job = claim["job"]
    with candidate_checkout(workdir, job, git_lock, cancel) as (tree, base, head), readonly_review_tree(tree):
        if cancel.is_set():
            raise TimeoutError("pre-land claim expired during checkout")
        config = claim["project_config"]
        pre_land = {**review_pre_land_cfg(config), "timeout_seconds": cancel.deadline - time.monotonic()}
        return run_pre_land_candidate_review(
            task_packet=claim["task_packet"], base_sha=base, head_sha=head,
            candidate_tree_oid=job["candidate_tree_oid"], workdir=tree, cancel_event=cancel,
            project_config=with_review_section(config, pre_land=pre_land),
            solution_catalog_lines=load_reviewer_solution_catalog(config, tree),
        )


def _run_pre_land_job(client, path, args, claim, worker_id, git_lock=None):
    job = claim["job"]
    endpoint = f"{path}/{check_sha256(job['fingerprint'], 'fingerprint')}"
    owner = {"worker_id": worker_id, "claim_token": job["claim_token"]}
    if "claim_generation" in job:
        owner["claim_generation"] = job["claim_generation"]
    stop = threading.Event()
    started = time.monotonic()
    # Use the server's remaining duration so worker and Core clocks may differ.
    if "remaining_exec_seconds" in claim:
        budget = claim["remaining_exec_seconds"]
    elif "exec_deadline" in job:
        budget = job["exec_deadline"] - time.time()
    else:
        budget = review_pre_land_cfg(claim["project_config"]).get("timeout_seconds", 300)
    cancel = ReviewCancellation(stop, started + budget)

    def heartbeat():
        while not cancel.wait(args.heartbeat_seconds):
            try:
                client.request("POST", endpoint + "/heartbeat", {**owner, "lease_seconds": args.lease_seconds})
            except (urllib.error.HTTPError, _LocalAppError) as exc:
                if exc.status in (404, 409):
                    stop.set()
                    return
                logging.getLogger(__name__).warning("Pre-land review heartbeat failed", exc_info=True)
            except Exception:
                logging.getLogger(__name__).warning("Pre-land review heartbeat failed", exc_info=True)

    thread = threading.Thread(target=heartbeat, daemon=True)
    thread.start()
    try:
        try:
            review = _review_pulled_candidate(args.workdir, claim, git_lock, cancel=cancel)
        except Exception as exc:
            review = {"verdict": "error", "error": f"{type(exc).__name__}: {exc}", "findings": []}
        if cancel.is_set():
            return {"worker_id": worker_id, "fingerprint": job["fingerprint"],
                    "error": "pre-land review claim expired or changed"}
        return client.request("POST", endpoint + "/report",
                              {**owner, "review": review, "elapsed_s": time.monotonic() - started})
    finally:
        stop.set()
        thread.join()


def _pre_land_worker(pid, args, client):
    if not math.isfinite(args.heartbeat_seconds) or args.heartbeat_seconds <= 0 or args.max_jobs < 1:
        raise ValidationError("--heartbeat-seconds and --max-jobs must be positive")
    if type(args.concurrency) is not int or not 1 <= args.concurrency <= 8:
        raise ValidationError("--concurrency must be an integer from 1 to 8")
    path = f"/v1/projects/{_q(pid)}/pre-land-reviews"

    def claim(worker_id):
        response = client.request("POST", path + "/claim", {"worker_id": worker_id, "lease_seconds": args.lease_seconds})
        return response if response["claimed"] else None

    def review(worker_id, response, git_lock=None):
        return _run_pre_land_job(client, path, args, response, worker_id, git_lock)

    if args.drain and args.concurrency > 1:
        results = drain_pre_land_slots(args, claim, review)
    else:
        results = []
        for _ in range(args.max_jobs if args.drain else 1):
            response = claim(args.worker_id)
            if response is None:
                break
            results.append(review(args.worker_id, response))
        if results:
            maybe_compact_preland_workdir(args.workdir)
    _emit({"project_id": pid, "worker_id": args.worker_id, "processed": len(results), "results": results})
    return 0


def _check_land_remote(root: Path, sha: str) -> None:
    remotes = extract_git_remotes(root)
    if not remotes:
        return
    doc = read_local_dcp_file(root)
    remote = resolve_canonical_remote(root, raw_doc=doc)
    guard = parse_workspace_guard_config(doc, default_remote=remote)
    if remote not in remotes:
        return
    try:
        tracked = _git_text(root, "branch", "-r", "--contains", sha, "--list", f"{remote}/*", timeout=5)
        if tracked.returncode == 0 and tracked.stdout.strip():
            return
        refs = _git_text(root, "ls-remote", "--", remote, timeout=5)
        if refs.returncode or any(line.startswith(sha + "\t") for line in refs.stdout.splitlines()):
            return
        base = f"refs/remotes/{remote}/{guard['main_branch']}"
        if _git_text(root, "merge-base", "--is-ancestor", sha, base, timeout=5).returncode == 0:
            return
    except (OSError, subprocess.TimeoutExpired):
        return
    raise ValidationError(
        f"commit {sha[:12]} does not appear to be pushed to remote '{remote}'; "
        "push your branch first or pass --no-preflight"
    )


def _resolve_land_commit(args: argparse.Namespace, client: CliClient) -> str:
    root = _find_git_toplevel(Path.cwd())
    if root is None:
        return args.commit
    try:
        resolved = _git_text(root, "rev-parse", "--verify", "--end-of-options", f"{args.commit}^{{commit}}")
    except (OSError, subprocess.TimeoutExpired):
        return args.commit
    if resolved.returncode:
        return args.commit
    sha = resolved.stdout.strip()
    try:
        if not args.no_preflight and sha == _git_text(root, "rev-parse", "--verify", "HEAD").stdout.strip():
            status = _git_text(root, "status", "--porcelain", "--untracked-files=no")
            status.check_returncode()
            if status.stdout:
                raise ValidationError("commit or stash tracked changes before landing HEAD, or pass --no-preflight")
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValidationError("cannot inspect tracked changes; check git status or pass --no-preflight") from exc
    args.local_staging = local_delivery.stage_local(root, args.project, args.task_id, sha)
    if not args.no_preflight and not args.local_staging and isinstance(client, CoreHttpClient):
        _check_land_remote(root, sha)
    return sha


def _submit_write(client: CliClient, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    if isinstance(client, CoreHttpClient):
        return client.request("POST", path, payload, timeout=90.0)
    return client.request("POST", path, payload)


def _dispatch_command(args: argparse.Namespace, client: CliClient) -> int:
    cmd = args.command
    if cmd in _COORD_COMMANDS:
        return dispatch_coord_command(args, client, emit=_emit)
    if cmd == "status":
        raw = output_views.is_raw(args)
        if getattr(args, "operation", None):
            pid = _resolve_project_id(args, client)
            receipt = client.request("GET", f"/v1/projects/{_q(pid)}/operations/{_q(args.operation)}")
            describe_operation(args, pid, receipt)
            return _emit(output_views.format_operation_receipt(args, pid, receipt, raw=raw))
        return _emit(output_views.format_project_status(quickstart.status(args, client), raw=raw))

    if cmd == "land":
        wait_seconds = getattr(args, "wait", None)
        if wait_seconds is not None and (not math.isfinite(wait_seconds) or wait_seconds <= 0):
            raise UsageError("--wait requires a positive finite timeout")
        if args.catalog_governance_reason is not None and args.task_id is not None:
            raise ValidationError(
                "catalog governance land cannot carry --task (remove --task or --catalog-governance-reason)"
            )
    binding_dir = getattr(args, "worktree", None)
    pid = _resolve_project_id(args, client, cwd=binding_dir if isinstance(binding_dir, Path) else None)
    args.project = pid
    if cmd == "land":
        checks = getattr(args, "local_checks_json", None)
        if checks is not None and not args.skip_ci_reason:
            raise UsageError("--local-checks-json requires --skip-ci-reason")
        raw_checks = _load_json_flag_value(checks, "--local-checks-json") if checks is not None else []
        bound = local_delivery.bind_land(args, pid)
        if bound and args.wait is None and sys.stdin.isatty() and sys.stdout.isatty() and not args.no_wait:
            args.wait = 300
        advisory = local_delivery.contract_advisory(client, pid, args.task_id) if bound and not args.no_preflight else None
        land_commit = _resolve_land_commit(args, client)
        if bound and not args.no_preflight:
            path_observation.before_land(client, pid, args, land_commit)
    if cmd == "operations":
        return quickstart.operations(args, client, pid, _emit)
    if cmd == "recover" and args.action == "resolve":
        return _emit(
            client.request("POST", f"/v1/projects/{_q(pid)}/operations/{_q(args.operation)}/resolve", {
                "expected_version": args.version, "outcome": args.outcome, "evidence": loads_strict_json(args.evidence, max_bytes=512 * 1024),
            }),
        )
    if cmd == "guide":
        suffix = "?compact=true" if args.compact else ""
        resp = client.request("GET", f"/v1/projects/{_q(pid)}/guide{suffix}")
        if getattr(args, "as_json", False):
            _emit(resp)
        elif isinstance(resp, dict) and isinstance(resp.get("markdown"), str):
            print(resp["markdown"])
        else:
            _emit(resp)
        return 0
    if cmd == "task":
        return _dispatch_task_command(pid, args, client)
    if cmd == "patrol":
        return run_patrol_command(project_id=pid, args=args, client=client, emit=_emit)
    if cmd == "compound":
        registry = project_harness_registry(client, pid) if args.action == "distill" else None
        return run_compound_command(project_id=pid, args=args, client=client, emit=_emit, registry=registry)
    if cmd == "acceptance":
        if args.action == "reconcile":
            return _emit(client.request("POST", f"/v1/projects/{_q(pid)}/goal-catalog/reconcile",
                                {"auto_calibrate_premature_done": args.auto_calibrate_premature_done}))
        if args.action == "status":
            return _emit(client.request("GET", f"/v1/projects/{_q(pid)}/acceptance/batch-status"))
        if args.action == "pre-land-status":
            query = {"limit": args.limit}
            if args.window_hours is not None:
                if not 0 < args.window_hours <= 720:
                    raise ValidationError("--window-hours must be a positive number up to 720")
                query["window_hours"] = args.window_hours
            return _emit(client.request("GET", f"/v1/projects/{_q(pid)}/pre-land-reviews?{urlencode(query)}"))
        if args.action == "pre-land-purge":
            return _emit(client.request("POST", f"/v1/projects/{_q(pid)}/pre-land-reviews/purge-stale",
                                {"include_stale_base": bool(args.include_stale_base)}))
        if args.action == "pre-land-worker":
            return _pre_land_worker(pid, args, client)
        if args.action == "review-batch":
            result = {}
            rc = run_acceptance_review_batch(project_id=pid, args=args, client=client, emit=result.update)
            if rc:
                return report_receipt(result, rc)
            return _emit(result)
        if args.action == "award":
            return _emit(
                client.request("POST", f"/v1/projects/{_q(pid)}/goal-catalog/award", _build_award_payload(args)),
            )
        return 0
    if cmd == "pr":
        return _emit(
            client.request("POST", f"/v1/projects/{_q(pid)}/gate", {"aggregate_key": args.aggregate or "pr:0", "commit_sha": args.commit}),
        )
    if cmd == "verify":
        if args.no_reuse and args.operation_id is None:
            args.operation_id = new_verify_attempt_id()
        vmode = "full" if getattr(args, "full", False) else getattr(args, "mode", "targeted")
        return _emit(
            _submit_write(
                client,
                f"/v1/projects/{_q(pid)}/verify",
                {
                    "aggregate_key": args.aggregate,
                    "commit_sha": args.commit,
                    "base_sha": args.base,
                    "mode": vmode,
                    "allow_reuse": not args.no_reuse,
                    "operation_id": args.operation_id,
                },
            ),
        )
    if cmd == "schedule":
        if args.action == "list":
            return _emit(client.request("GET", f"/v1/projects/{_q(pid)}/schedules"))
        if args.action == "delete":
            return _emit(client.request("DELETE", f"/v1/projects/{_q(pid)}/schedules/{_q(args.schedule_id)}"))
        pl = schedule_payload(args)
        return _emit(
            client.request(
                "POST",
                f"/v1/projects/{_q(pid)}/schedules",
                {
                    "schedule_id": args.schedule_id,
                    "kind": args.kind,
                    "interval_seconds": float(args.interval_seconds),
                    "payload": pl,
                    "enabled": not bool(args.disabled),
                },
            ),
        )
    if cmd == "deliver":
        return _emit(
            _submit_write(
                client,
                f"/v1/projects/{_q(pid)}/deliver",
                {
                    "aggregate_key": args.aggregate,
                    "commit_sha": args.commit,
                    "expected_base_sha": args.expected_base,
                    "pr_number": args.pr_number,
                    "owner_target": args.owner_target,
                    **(
                        {"commit_message": args.commit_message}
                        if getattr(args, "commit_message", None) is not None
                        else {}
                    ),
                },
            ),
        )
    if cmd == "land":
        land_resp = _submit_write(
            client,
            f"/v1/projects/{_q(pid)}/land",
            {
                **({"operation_id": args.operation_id} if getattr(args, "operation_id", None) else {}),
                **({"supersede_operation_id": args.supersede.strip()} if (getattr(args, "supersede", None) or "").strip() else {}),
                "commit_sha": land_commit,
                "expected_base_sha": args.expected_base,
                "aggregate_key": args.aggregate,
                "task_id": args.task_id,
                "claim_token": getattr(args, "claim_token", None),
                **(
                    {"ack_spec_rev": int(args.ack_spec_rev)}
                    if getattr(args, "ack_spec_rev", None) is not None
                    else {}
                ),
                "author_model": getattr(args, "author_model", None) or os.environ.get("DCP_AUTHOR_MODEL") or None,
                "pr_number": args.pr_number,
                "owner_target": args.owner_target,
                **(
                    {"commit_message": args.commit_message}
                    if getattr(args, "commit_message", None) is not None
                    else {}
                ),
                "skip_ci_reason": args.skip_ci_reason,
                **({"local_checks": local_checks(raw_checks, land_commit)} if checks is not None else {}),
                "catalog_governance_reason": getattr(args, "catalog_governance_reason", None),
                "comment_affected_issues": bool(getattr(args, "comment_affected_issues", False)),
                **({"sync_github": False} if args.no_sync_github else {}),
            },
        )
        if advisory:
            land_resp["interface_advisory"] = advisory
        if not getattr(client, "is_local", False) and isinstance(land_resp, dict):
            op_obj = land_resp.get("operation") if isinstance(land_resp.get("operation"), dict) else {}
            op_state = str(op_obj.get("state") or "").strip().lower()
            if op_state in ("succeeded", "queued", "running"):
                trigger_background_mirror_sync(
                    pid,
                    operation_id=op_obj.get("operation_id"),
                    operation_state=op_state,
                    config_path=getattr(args, "config", None),
                    core_url=getattr(args, "core_url", None),
                    token_env=getattr(args, "token_env", None),
                    land_commit=land_commit,
                )
        if (isinstance(client, _LocalAppClient) and getattr(args, "wait", None) and getattr(args, "local_staging", False)
                and land_resp["operation"]["state"] == "queued"):
            local_delivery.start_local_worker(client.app.db.path, pid, land_resp["operation"]["operation_id"])
        return finish_land(client, args, pid, land_resp, _emit, clock=time)
    return 0


def _load_json_flag_value(raw: str, flag_name: str) -> Any:
    text = raw
    if raw.startswith("@"):
        file_path = Path(raw[1:]).expanduser()
        if not file_path.is_file():
            raise ValidationError(f"{flag_name} file not found: {file_path}")
        text = file_path.read_text(encoding="utf-8")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"invalid JSON for {flag_name}: {exc}") from exc


def _resolve_project_update_spec(args: argparse.Namespace, *, client: CliClient) -> tuple[ProjectSpec, float]:
    raw_mv = getattr(args, "milestone_views_json", None)
    raw_signoff = getattr(args, "review_signoff_json", None)
    raw_patrol = getattr(args, "patrol_json", None)
    raw_notify = getattr(args, "operator_notify_json", None)
    raw_git_backup = getattr(args, "git_backup_json", None)
    raw_gpm = getattr(args, "goal_progress_mode", None)
    mv_override: list[dict[str, Any]] | None = None
    signoff_override: dict[str, Any] | None = None
    patrol_override: dict[str, Any] | None = None
    notify_override: dict[str, Any] | None = None
    git_backup_override: dict[str, Any] | None = None

    if raw_mv is not None:
        mv_override = validate_milestone_views_config(
            _load_json_flag_value(raw_mv, "--milestone-views-json")
        )
    if raw_signoff is not None:
        signoff_override = _load_json_flag_value(raw_signoff, "--review-signoff-json")
        validate_signoff(signoff_override)
    if raw_patrol is not None:
        patrol_override = validate_patrol_config(
            _load_json_flag_value(raw_patrol, "--patrol-json")
        )
    if raw_notify is not None:
        notify_override = validate_operator_notify_config(
            _load_json_flag_value(raw_notify, "--operator-notify-json")
        )
    if raw_git_backup is not None:
        git_backup_override = validate_git_backup_config(
            _load_json_flag_value(raw_git_backup, "--git-backup-json")
        )

    if (
        args.manifest is None
        and mv_override is None
        and signoff_override is None
        and patrol_override is None
        and notify_override is None
        and git_backup_override is None
        and raw_gpm is None
    ):
        raise ValidationError(
            "project update requires a manifest path and/or --milestone-views-json / --review-signoff-json / --patrol-json / --operator-notify-json / --git-backup-json / --goal-progress-mode"
        )

    if args.manifest is not None:
        base_spec = ProjectSpec.from_file(args.manifest)
        if getattr(args, "project", None) and args.project != base_spec.project_id:
            raise ValidationError(
                f"--project '{args.project}' does not match manifest project_id '{base_spec.project_id}'"
            )
    pid = base_spec.project_id if args.manifest is not None else _resolve_project_id(args, client)
    resp = client.request("GET", f"/v1/projects/{_q(pid)}")
    proj_dict = (
        resp.get("project")
        if isinstance(resp, dict) and isinstance(resp.get("project"), dict)
        else resp
    )
    if not isinstance(proj_dict, dict):
        raise ControlPlaneError(f"unexpected project response for '{pid}'")
    if args.manifest is None:
        base_spec = ProjectSpec.from_dict(proj_dict)

    new_cfg = dict(base_spec.config)
    if mv_override is not None:
        if mv_override:
            new_cfg["milestone_views"] = mv_override
        else:
            new_cfg.pop("milestone_views", None)
    elif "milestone_views" in new_cfg and new_cfg["milestone_views"] is not None:
        new_cfg["milestone_views"] = validate_milestone_views_config(new_cfg["milestone_views"])

    if signoff_override is not None:
        review = dict(review_cfg(new_cfg))
        if signoff_override:
            review["signoff"] = signoff_override
        else:
            review.pop("signoff", None)
        new_cfg["review"] = review

    if patrol_override is not None:
        if patrol_override:
            new_cfg["patrol"] = patrol_override
        else:
            new_cfg.pop("patrol", None)
    elif "patrol" in new_cfg and new_cfg["patrol"] is not None:
        validated_patrol = validate_patrol_config(new_cfg["patrol"])
        if validated_patrol:
            new_cfg["patrol"] = validated_patrol
        else:
            new_cfg.pop("patrol", None)

    if notify_override is not None:
        if notify_override:
            new_cfg["operator_notify"] = notify_override
        else:
            new_cfg.pop("operator_notify", None)
    elif "operator_notify" in new_cfg and new_cfg["operator_notify"] is not None:
        validated_notify = validate_operator_notify_config(new_cfg["operator_notify"])
        if validated_notify:
            new_cfg["operator_notify"] = validated_notify
        else:
            new_cfg.pop("operator_notify", None)

    if git_backup_override is not None:
        if git_backup_override:
            new_cfg["git_backup"] = git_backup_override
        else:
            new_cfg.pop("git_backup", None)
    elif "git_backup" in new_cfg and new_cfg["git_backup"] is not None:
        validated_gb = validate_git_backup_config(new_cfg["git_backup"])
        if validated_gb:
            new_cfg["git_backup"] = validated_gb
        else:
            new_cfg.pop("git_backup", None)

    if raw_gpm is not None:
        gc_cfg = dict(new_cfg.get("goal_catalog") or {}) if isinstance(new_cfg.get("goal_catalog"), dict) else {}
        gc_cfg["progress_mode"] = raw_gpm
        new_cfg["goal_catalog"] = gc_cfg

    return ProjectSpec(
        project_id=base_spec.project_id,
        provider=base_spec.provider,
        host=base_spec.host,
        repository_id=base_spec.repository_id,
        repository_slug=base_spec.repository_slug,
        default_branch=base_spec.default_branch,
        adapter=base_spec.adapter,
        config=new_cfg,
    ), proj_dict["updated_at"]


def _handle_project(args: argparse.Namespace, remote: CoreHttpClient | None) -> int:
    if args.action == "init":
        client: CliClient = remote if remote is not None else _LocalAppClient(_build_local_app(args))
        return _emit(onboarding.project_anchor(args, client))

    client = remote if remote is not None else _LocalAppClient(_build_local_app(args))
    if args.action in ("diff", "explain"):
        return project_policy.inspect_policy(args, client, _emit)
    if args.action == "register":
        spec = ProjectSpec.from_file(args.manifest)
        result = client.request("POST", "/v1/projects", spec.to_dict())
    elif args.action == "update":
        spec, expected = _resolve_project_update_spec(args, client=client)
        result = client.request("PATCH", f"/v1/projects/{_q(spec.project_id)}",
                                {**spec.to_dict(), "expected_updated_at": expected})
    elif args.action == "list":
        result = client.request("GET", "/v1/projects")
    elif args.action == "show":
        result = client.request("GET", f"/v1/projects/{_q(args.project_id)}")
    elif args.action == "backup":
        pid = _resolve_project_id(args, client)
        if getattr(args, "status", False):
            result = client.request("GET", f"/v1/projects/{_q(pid)}/git-backup/status")
            _emit(result)
            return 0
        result = _submit_write(
            client,
            f"/v1/projects/{_q(pid)}/git-backup/sync",
            {
                "force_check": not bool(getattr(args, "no_force_check", False)),
                "allow_disabled": bool(getattr(args, "allow_disabled", False)),
            },
        )
        sync_res = result.get("result") if isinstance(result, dict) else None
        if not isinstance(sync_res, dict) or not sync_res.get("ok"):
            return emit_error("backup_failed", "Project backup failed", details=result)
        return _emit(result)
    else:
        result = client.request("POST", f"/v1/projects/{_q(args.project_id)}/{args.action}")
    _emit(result["projects" if args.action == "list" else "project"])
    return 0


def _handle_mirror(args: argparse.Namespace) -> int:
    act = args.action
    if act == "sync":
        res = sync_mirrors(
            project_id=getattr(args, "project", None),
            sync_all=bool(getattr(args, "sync_all", False)),
            registry_path=getattr(args, "mirrors_file", None),
            wait_operation_id=getattr(args, "wait_op", None),
            wait_timeout=float(getattr(args, "wait_timeout", 300.0)),
            config_path=getattr(args, "config", None),
            core_url=getattr(args, "core_url", None),
            token_env=getattr(args, "token_env", None),
            land_worktree=getattr(args, "land_worktree", None),
            land_commit=getattr(args, "land_commit", None),
            auto_gc=False if bool(getattr(args, "no_auto_gc", False)) else None,
        )
        if not bool(getattr(args, "quiet", False)):
            _emit(res)
        return 0
    if act == "list":
        _emit({"mirrors": inspect_mirrors_health(registry_path=getattr(args, "mirrors_file", None))})
        return 0
    if act == "register":
        raw_path = getattr(args, "path", None)
        if raw_path is not None:
            target = raw_path.expanduser().resolve()
        else:
            cwd = Path.cwd().resolve()
            target = _find_git_toplevel(cwd) or cwd
        pid = str(getattr(args, "project", None) or "").strip()
        if not pid:
            local_doc = read_local_dcp_file(target)
            raw_pid = local_doc.get("project_id") or local_doc.get("project")
            if isinstance(raw_pid, dict):
                raw_pid = raw_pid.get("id") or raw_pid.get("project_id")
            if isinstance(raw_pid, str) and raw_pid.strip():
                pid = raw_pid.strip()
        if not pid:
            raise ValidationError("project ID is required (pass --project <id> or ensure .dcp.toml exists)")
        guard_files = _parse_csv_values(args.guard_files) if getattr(args, "guard_files", None) else None
        res = register_local_mirror(
            pid,
            target,
            canonical_remote=getattr(args, "canonical_remote", None),
            main_branch=getattr(args, "main_branch", None),
            guard_files=guard_files,
            behind_warn_commits=getattr(args, "behind_warn_commits", None),
            auto_ff_mirror=(False if getattr(args, "no_auto_ff_mirror", False) else None),
            registry_path=getattr(args, "mirrors_file", None),
        )
        _emit(res)
        return 0
    if act == "unregister":
        _emit(
            unregister_local_mirror(
                args.project,
                registry_path=getattr(args, "mirrors_file", None),
            )
        )
        return 0
    if act == "install-daemon":
        _emit(
            install_mirror_daemon(
                interval_seconds=int(args.interval),
                dcp_bin=getattr(args, "dcp_bin", None),
                dry_run=bool(getattr(args, "dry_run", False)),
                load_service=not bool(getattr(args, "no_load", False)),
            )
        )
        return 0
    if act == "uninstall-daemon":
        _emit(
            uninstall_mirror_daemon(
                unload_service=not bool(getattr(args, "no_unload", False)),
            )
        )
        return 0
    if act == "gc":
        from .daemon_mirror import handle_mirror_gc_cli
        return handle_mirror_gc_cli(args, _emit)
    return 0


def _handle_hook(args: argparse.Namespace) -> int:
    act = args.action
    if act == "session-start":
        ss_argv: list[str] = []
        if getattr(args, "host", None):
            ss_argv.extend(["--host", str(args.host)])
        if getattr(args, "mirrors_file", None):
            ss_argv.extend(["--mirrors-file", str(args.mirrors_file)])
        return run_session_start_cli(ss_argv)
    if act == "post-compact":
        from .guard_session import run_post_compact_cli
        return run_post_compact_cli(["--host", str(args.host)] if getattr(args, "host", None) else [])
    if act == "guard-watch":
        from .guard_session import run_guard_watch_cli
        gw_argv = [w for flag, attr in (("--host", "host"), ("--mirrors-file", "mirrors_file"), ("--cache-seconds", "cache_seconds"))
                   if getattr(args, attr, None) is not None for w in (flag, str(getattr(args, attr)))]
        return run_guard_watch_cli(gw_argv)
    if act == "task-watch":
        return run_task_watch_cli(watch_argv(args))
    if act == "coord-watch":
        from .coord_relay import run_coord_watch_cli
        return run_coord_watch_cli(watch_argv(args))
    if act == "install":
        hosts = _parse_csv_values([args.hosts])
        try:
            res = install_hooks(
                hosts=hosts,
                dcp_bin=getattr(args, "dcp_bin", None),
                antigravity_config=getattr(args, "antigravity_config", None),
                codex_hooks_config=getattr(args, "codex_hooks_config", None),
                codex_toml_config=getattr(args, "codex_toml_config", None),
                claude_config=getattr(args, "claude_config", None),
            )
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        _emit(res)
        return 0
    if act == "uninstall":
        hosts = _parse_csv_values([args.hosts])
        try:
            res = uninstall_hooks(
                hosts=hosts,
                antigravity_config=getattr(args, "antigravity_config", None),
                codex_hooks_config=getattr(args, "codex_hooks_config", None),
                claude_config=getattr(args, "claude_config", None),
            )
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        _emit(res)
        return 0
    if act in ("status", "inspect"):
        _emit(
            inspect_hooks(
                config_path=args.config, core_url=args.core_url, token_env=args.token_env,
                antigravity_config=getattr(args, "antigravity_config", None),
                codex_hooks_config=getattr(args, "codex_hooks_config", None),
                codex_toml_config=getattr(args, "codex_toml_config", None),
                claude_config=getattr(args, "claude_config", None),
            )
        )
        return 0
    return 0


def _handle_worktree(args: argparse.Namespace) -> int:
    from .worktree_hooks import SetupFailed

    act = args.action
    if act == "create":
        try:
            res = create_worktree(
                args.name,
                project_id=getattr(args, "project", None),
                branch=getattr(args, "branch", None),
                root_dir=args.worktree_dir,
                hydrate=not args.no_hydrate,
                hooks=not args.no_hooks,
                fetch=not bool(getattr(args, "no_fetch", False)),
                registry_path=args.mirrors_file or local_delivery.registry_path(args),
            )
        except SetupFailed as exc:
            return emit_error("worktree_setup_failed", str(exc), details=exc.receipt)
        except (ValueError, RuntimeError) as exc:
            raise ValidationError(str(exc)) from exc
        # Worktree creation also accepts arbitrary slugs and works offline.
        # If the name is an active task, bind its current server epoch.
        res["claim_bound"] = False
        pid = res["project_id"]
        worktree = Path(res["worktree_path"])
        try:
            client = _resolve_remote_client(args)
            if client is None and args.db:
                client = _LocalAppClient(_build_local_app(args))
            if client is not None:
                packet = client.request("GET", f"/v1/projects/{_q(pid)}/tasks/{_q(args.name)}/context")
                res["claim_bound"] = bool(bind_task_claim(pid, packet["context"], cwd=worktree, explicit=True))
            else:
                # A claim acquired before worktree creation can be carried
                # offline. The watcher still validates its token and epoch.
                for source in (Path.cwd(), Path(res["mirror_repo_path"])):
                    pointer = read_local_claim_state(source)
                    if pointer and (pointer["project_id"], pointer["task_id"]) == (pid, args.name):
                        res["claim_bound"] = bool(write_local_claim_state(
                            pid, args.name, pointer["claim_token"], cwd=worktree,
                            claimed_at=pointer.get("claimed_at"), acked_spec_rev=pointer.get("acked_spec_rev", 1),
                        ))
                        break
        except (ControlPlaneError, OSError, ValueError) as exc:
            res["claim_lookup_error"] = type(exc).__name__
        _emit(res)
        return 0
    if act == "gc":
        try:
            res = gc_worktrees(
                project_id=getattr(args, "project", None),
                stale_commits=int(getattr(args, "stale_commits", DEFAULT_BEHIND_WARN_COMMITS)),
                apply=bool(getattr(args, "apply", False)), hooks=not args.no_hooks, force=args.force,
                registry_path=getattr(args, "mirrors_file", None),
                landed_grace_seconds=getattr(args, "landed_grace_seconds", None),
                config_path=getattr(args, "config", None), core_url=getattr(args, "core_url", None),
                token_env=getattr(args, "token_env", None), db_path=getattr(args, "db", None),
            )
        except (ValueError, RuntimeError) as exc:
            raise ValidationError(str(exc)) from exc
        _emit(res)
        return 0
    return 0


def _serve(args, app, *, on_ready=None):
    validate_http_bind(app, args.host)
    raw_log_file = getattr(args, "log_file", None) or os.environ.get("DCP_LOG_FILE") or None
    log_handler = None
    access_logger = None
    if raw_log_file:
        log_handler = configure_rotating_file_logging(
            raw_log_file,
            max_bytes=int(getattr(args, "log_max_bytes", DEFAULT_LOG_MAX_BYTES)),
            backup_count=int(getattr(args, "log_backup_count", DEFAULT_LOG_BACKUP_COUNT)),
        )
        access_logger = logging.getLogger("dcp.server.http")
    try:
        with app.workspaces.service_lock():
            startup_rec = app.reconcile_on_startup()
            server = create_http_server(
                app,
                host=args.host,
                port=args.port,
                access_logger=access_logger,
            )
            pool = WorkerPool(app, concurrency=args.workers) if args.workers > 0 else None

            with shutdown_signals(app.lifecycle, server=server):
                if pool is not None:
                    pool.start()
                raw_host = args.host[1:-1] if args.host.startswith("[") and args.host.endswith("]") else args.host
                host = f"[{raw_host}]" if ":" in raw_host else raw_host
                app.service_info = {"pid": os.getpid(), "workers": pool.concurrency if pool else 0,
                                    "url": f"http://{host}:{server.server_port}"}
                if app.auth is not None or app.proxy_access.enabled:
                    app.service_info["requires_auth"] = True
                if is_loopback_host(args.host):
                    app.service_info["db"] = str(app.db.path.resolve())
                startup_msg = (
                    f"dcp v{__version__} listening on {app.service_info['url']} "
                    f"(owner={startup_rec['owner_id']}, reaped={len(startup_rec['containers'].get('reaped') or ())}, "
                    f"preserved={len(startup_rec['containers'].get('preserved') or ())})"
                )
                if log_handler is not None:
                    logging.getLogger("dcp.server").info("%s", startup_msg)
                if on_ready:
                    on_ready(app.service_info)
                else:
                    print(startup_msg, file=sys.stderr)
                try:
                    with publish_service(app.db.path, app.service_info):
                        server.serve_forever(poll_interval=0.5)
                finally:
                    app.lifecycle.shutdown(app, pool=pool, server=server)
    finally:
        close_rotating_handler(log_handler)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        mode = validate_connection_target(args)
        if args.command == "harness":
            return harness_cli.run(args, _emit)
        if args.command == "agent":
            return agent_cli.run(args, _emit)
        if args.command in ("backup", "restore"):
            from . import backup
            _emit(backup.run(args, args.db or _default_db_path()))
            return 0
        if (args.command == "task" and args.action == "decision"
                and not (args.decision_action or args.answer or args.answers_json)):
            raise ValidationError("decision requires --action, --answers or --answer")
        if args.command == "mirror":
            return _handle_mirror(args)
        if args.command == "hook":
            return _handle_hook(args)
        if args.command == "worktree":
            return _handle_worktree(args)
        if args.command == "up":
            def foreground(options, ready):
                service = parser.parse_args(options)
                return _serve(service, _build_local_app(service), on_ready=ready)
            return quickstart.up(args, _emit, foreground=foreground)

        if args.command == "coord" and mode == "local_tool":
            return _emit(local_coord_command(args))
        if args.command == "project" and args.action == "lint":
            return project_policy.lint_manifest(args)
        if args.command == "demo":
            remote = _resolve_remote_client(args) if args.core_url is not None or args.config is not None else None
            return quickstart.demo(args, remote, _emit)
        remote = None if mode == "local_db_only" else _resolve_remote_client(args)

        if args.command == "init":
            return onboarding.initialize(args, _LocalAppClient(_build_local_app(args)), _emit)
        if args.command == "doctor":
            target = (args.db or _default_db_path()).expanduser()
            if remote is None and not target.is_file():
                return emit_error("delivery_unavailable", f"Local database does not exist: {target}",
                                  details={"ok": False, "target": str(target)})
            return doctor.run(args, remote or _LocalAppClient(_build_local_app(args)), _emit)
        if args.command in ("notify", "failures"):
            client: CliClient = remote if remote is not None else _LocalAppClient(_build_local_app(args))
            runner_fn = run_notify_command if args.command == "notify" else run_failures_command
            return runner_fn(args, client=client, emit=_emit, resolve_project_id=_resolve_project_id)

        if args.command == "runner":
            if remote is None:
                raise UsageError("runner requires --core-url or --config")
            runner = PullRunner(
                remote,
                runner_id=args.runner_id,
                workspace_root=args.workspace_root,
                capacity_gate=_capacity_gate(args, (args.db or _default_db_path()).parent, args.workspace_root),
            )
            with shutdown_signals(runner.lifecycle):
                did = runner.run(project_id=args.project, once=args.once, poll_seconds=args.poll_seconds)
            if args.once:
                _emit({"runner_id": args.runner_id, "processed": did})
            return 0

        if remote is None and args.command == "compound" and args.action == "distill" and args.dry_run:
            with local_preview_client(args.db or _default_db_path()) as client:
                return _dispatch_command(args, client)

        if args.command in _UNIFIED_COMMANDS or (args.command == "recover" and args.action == "resolve"):
            client: CliClient = remote if remote is not None else _LocalAppClient(_build_local_app(args))
            return _dispatch_command(args, client)

        if args.command == "project":
            return _handle_project(args, remote)

        app = _build_local_app(args)

        if args.command == "recover":
            if args.action == "expire-leases":
                _emit(
                    {
                        "expired_ops": [e.to_dict() for e in expire_operation_leases(app)],
                        "expired_events": app.inbox.expire_event_leases(),
                        "expired_tasks": app.tasks.expire_task_leases(),
                        "unblocked_due_tasks": app.tasks.unblock_due_tasks(),
                        "expired_notifications": app.notifications.recover_expired_leases(),
                    }
                )
            elif args.action == "prune":
                res = app.db.prune_terminal(
                    older_than_seconds=args.older_than_days * 86400,
                    cas_max_bytes=int(args.cas_max_mb * 1024 * 1024),
                )
                res["stale_workspaces_removed"] = app.workspaces.cleanup_stale_runs()
                res["mirrors_gc_count"] = app.workspaces.gc_mirrors()
                res["caches_evicted"] = app.workspaces.evict_shared_caches()
                bare_prune = prune_project_bare_repos(
                    app.projects.list(),
                    older_than_seconds=args.older_than_days * 86400,
                )
                res["bare_repos_pruned"] = bare_prune["repos_scanned"]
                res["staging_refs_pruned"] = bare_prune["refs_deleted"]
                res["bare_repos_gc_runs"] = bare_prune["gc_runs"]
                _emit(res)
            return 0

        if args.command == "serve":
            return _serve(args, app)

        if args.command == "worker":
            pool = WorkerPool(app, concurrency=args.workers, poll_interval=args.poll_seconds)
            with shutdown_signals(app.lifecycle):
                try:
                    if args.once:
                        app.lifecycle.run_until_stopped("worker-once", pool.run_once)
                        _emit(pool.stats.snapshot())
                    else:
                        pool.start()
                        with worker_presence(app.db.path):
                            app.lifecycle.stopping.wait()
                finally:
                    app.lifecycle.shutdown(app, pool=pool)
            return 0

        return 0
    except BOUNDARY_ERRORS as exc:
        return report_exception(exc, args)
    except Exception as exc:
        # Plugin and transport implementations can raise exceptions outside the domain hierarchy.
        return emit_error("internal_error", f"{type(exc).__name__}: {exc}")
