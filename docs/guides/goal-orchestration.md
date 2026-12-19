# Goal-driven orchestration, typed dependencies, and safe automatic continuation

DCP preserves plain `depends_on` as the authoritative start prerequisite for all projects while
providing typed dependency semantics, read-only goal orchestration projections, shadow comparison,
and generation-fenced automatic continuation wakes.

## Typed dependency semantics

Four link roles distinguish execution prerequisites from completion gates, scoped conditions, and
visibility-only tracking:

| Role | Field / Kind | Blocks start (`pending` -> `ready`)? | Blocks completion (`evaluate_task_completion`)? | Included in goal visibility? |
| --- | --- | --- | --- | --- |
| Start prerequisite | `depends_on` (`start`) | Yes | Yes (must start first) | Yes (hard closure) |
| Acceptance / completion dependency | `dependency_links` (`kind="acceptance"`) | No (parallel work allowed) | Yes (`acceptance_dependencies` hold -> `awaiting_acceptance`) | Yes (hard closure) |
| Conditional dependency | `dependency_links` (`kind="conditional"`) | Only when `gate_phase="start"` and predicate is active | Only when `gate_phase="acceptance"` and predicate is active | Yes (hard closure) |
| Affiliation / optional link | `dependency_links` (`kind="affiliation"` or `kind="optional"`) | Never | Never | Yes (tracked non-gating closure) |

Justified independent tasks outside a goal anchor can set `--standalone-reason` so graph diagnostics
classify them as `justified_standalone_tasks` rather than omitted goal items.

### Authoring typed links via CLI

```sh
dcp task add --project <PROJECT_ID> --title "Prepare release artifacts" --acceptance-dep <TASK_ID>
dcp task add --project <PROJECT_ID> --title "Track optional benchmark" --affiliate <TASK_ID>
dcp task add --project <PROJECT_ID> --title "Standalone maintenance" --standalone-reason "Independent tooling outside milestone anchors"
dcp task update --project <PROJECT_ID> --id <TASK_ID> --clear-dependency-links --reason "Remove obsolete typed links"
```

Hard cycles across `start`, `acceptance`, and `conditional` edges are rejected on write. Non-gating
`affiliation` and `optional` links never turn optional items into hard milestone gates.

## Read-only goal orchestration view and shadow comparison

Inspect live parallelizable work, exact blocking reasons, current owner/session state, concrete
advisory next actions, and end-state gaps without mutating tasks, locks, or project config:

```sh
dcp task orchestrate --project <PROJECT_ID>
dcp task orchestrate --project <PROJECT_ID> --anchor <TASK_ID> --shadow-compare
```

Key guarantees:

- **Strictly read-only**: `GET /v1/projects/{pid}/goals/orchestration` and `dcp task orchestrate`
  never modify tasks, leases, operations, or project configuration.
- **DAG priority propagation & top-level parallelism**: Upstream hard prerequisites (`depends_on`,
  `acceptance`, and active `conditional` links, excluding `optional`/`affiliation`) automatically
  inherit the highest priority (lowest numeric value) and gate urgency of their open downstream
  goals/anchors (`effective_priority`, `priority_inherited_from`, `blocks_gate`). Independent
  top-level `ready` tasks are surfaced directly in `parallelizable_tasks` in effective-priority
  order so coordinators can launch them concurrently without artificial file splitting.
- **Formal acceptance separated from task `done`**: `end_state_gap.all_hard_tasks_done` and
  `end_state_gap.all_subtasks_done` are reported separately from `end_state_gap.formal_acceptance_ready`.
  Completing sub-tasks never bypasses `requires_acceptance`, `requires_human_signoff`,
  `manual_acceptance`, or `goal_catalog` requirements and never counts as business GO.
- **Graph diagnostics**: Detects unreachable task IDs referenced in acceptance criteria/descriptions,
  omitted open goal tasks, hard/cross-edge cycles, and missing or cancelled dependencies (distinguishing
  high-severity hard breaks from low-severity optional breaks).
- **Shadow-first adoption**: Run with `--shadow-compare` before editing any existing project graph to
  compare legacy `depends_on`-only closure against typed hard/tracked closures and missing contract
  references with zero writes.

## Safe automatic continuation and recovery wakes

Building on [task resumption](task-resumption.md), DCP emits generation-fenced, idempotent
`dcp:continuation` mailbox notices only when live ownership and operation state confirm continuation
is safe:

1. **Dependency unblock**: Hard `depends_on` unblocks keep existing `dcp:dependency` wakes; clearing
   remaining `acceptance` or `acceptance`-phase `conditional` dependencies wakes the task owner to
   proceed with formal completion/acceptance (required signoffs still apply).
2. **Project resume (`paused` -> `active`)**: When a claimed task receives `409 project paused` on
   `land` or `verify`, DCP persists a secret-free pause marker in `kv_state`. Resuming the project
   emits at most one generation-fenced wake and clears the marker atomically across restarts.
3. **Recoverable delivery failure or non-user cancel**: Allowlisted recoverable failures
   (`base_branch_moved`, `requires_rebase`, transient/infra timeouts) and non-user cancellations
   (`cancel_source` in `maintenance`, `operator_cancel`, `shutdown`, `worker_restart`, or worker
   `shutdown_before_execution`) emit a re-verify wake. Explicit stops (`user_stop`, `author_stop`,
   unspecified manual cancel, `parked` tasks, or policy/signoff rejections) never auto-wake.
4. **Idle owner with actionable claim**: Maintenance sweeps wake registered `idle` endpoints holding
   valid, unblocked, non-stopped claims at most once per cooldown window.

### Safety invariants

- **Re-verify before acting**: Every notice is bound to `(project_id, task_id, owner_thread, harness, owner_gen)`
  and re-evaluated at read time (`dcp msg read --id <MESSAGE_ID> --ack`). Submitting a new candidate
  delivery retires older continuation notices automatically.
- **Uncertain outcomes are reconcile-only**: When an operation finishes as `uncertain`, DCP emits a
  `reconcile_only` notice and suppresses normal continuation wakes until an operator verifies side
  effects and settles the operation with `dcp recover resolve --project <PROJECT_ID> --operation <OP_ID> --version <VER> --outcome <verified-outcome> --evidence '{}'`.
- **Bounded retries**: Per-window and per-generation caps prevent infinite continuation loops across
  service restarts.
- **Human sovereignty**: Permissions, mandatory signoffs, escalations, and business/scientific
  decisions remain strictly human-controlled.

## Legacy compatibility and rollout checklist

1. **Legacy projects**: Projects using plain `depends_on` with no `milestone_views`, no
   `goal_catalog`, and no `dependency_links` continue working without migration.
2. **Shadow validation first**: Run `dcp task orchestrate --project <PROJECT_ID> --shadow-compare`
   in read-only mode to audit unreachable contract references and omitted tasks before modifying any
   live task graph.
3. **Maintenance-window cutover**: Coordinate a maintenance window with active sessions before
   restarting Core for an upgrade; avoid bulk-mutating live graphs, active claims, leases, or
   production configs during cutover.
