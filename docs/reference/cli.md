# CLI reference

Run `dcp --help` for global options. Add `--help` at any command or subcommand to inspect its accepted arguments. Commands and subcommands are listed below in parser order.

## Connection targets

Put one target before the command. Use `--db` for local SQLite, `--core-url` (optionally with `--token-env`) for an explicit server, or `--config` for a client profile. Remote-capable commands consult `DCP_CONFIG` and then the default client profile when no target is provided. With no remote configuration they can use the local application.

Within the selected target, project-scoped commands (including `status`, `task`, `land`, `guide`, and `compound`) resolve the project in strict precedence order:

1. Explicit `--project <PROJECT_ID>` flag
2. `DCP_PROJECT` environment variable
3. Checkout anchor (`.dcp.toml` or `.dcp.json`, searching upward to the Git root and falling back to the primary checkout from linked worktrees)
4. Git remote match (`git remote -v` matched against registered projects on Core)

Plain `dcp status` falls back to the global `/health` receipt only when none of these clues identifies a project, while preserving explicit missing-project (`--project`), ambiguous-remote, and authentication diagnostics.

| Mode | Examples |
| --- | --- |
| Remote capable | `dcp status`, `dcp task next` |
| Remote only | Pull runner and mirror sync, for example `dcp --config client.toml runner --once` |
| Local database only | `dcp up`, `dcp init`, `dcp serve`, `dcp worker`, `dcp --db <DB_PATH> backup snapshots/today`, `dcp --db <DB_PATH> recover prune` |
| Local tool | `dcp project lint project.toml`, `dcp restore snapshots/today recovery/state` |

## Exit codes and receipts

| Exit | Meaning |
| --- | --- |
| 0 | Command succeeded. An asynchronous submit can return success once queued. |
| 1 | Other error, failed operation or unsuccessful verification. |
| 2 | Invalid command usage or incompatible target. |
| 3 | Authentication or authorization failed (401/403). |
| 4 | Conflict or failed precondition (409/412). |
| 5 | Connection failure, request timeout or wait timeout. |
| 6 | Uncertain outcome requiring reconciliation. |

Machine-readable errors on stderr include `{code, http_status, message, retryable, next_action}`. The status and next action can be null. Successful JSON receipts go to stdout (pretty-printed on interactive terminals and compact single-line JSON when stdout is redirected or piped). Keep an operation's ID and poll its receipt if the wait times out.

Default task, operation, and delivery receipts omit claim credentials, including from nested objects and recovery commands. Use the matching worktree binding for heartbeat, acknowledgment, and delivery. Use `--raw` only for trusted machine consumers that need an unmodified success payload. Keep it out of logs and chat. For task actions with an optional claim (block, escalate, cancel, complete, requeue), pass `--bound` to require a matching local lease. An unbound operator action does not pick up a credential from the current checkout. Error receipts remain filtered, even when raw output was requested.

High-frequency inspection and receipt commands (`task list`, `task show`, `task add`, `task update`, `task note`, `task claim`, `operations list`, `status`, `land`, and `msg send|inbox|read|reply|ack`) emit compact default JSON views that preserve active workflow, verification and recovery semantics while omitting bulk historical logs, duplicated fields and static configuration trees. Use `dcp task list --query <TEXT> --limit 20` to filter task listings directly and `dcp operations list --text` for a tabular queue summary.

### Reading verification evidence

Scripts that need project configuration should use `dcp status --raw`. The default view deliberately omits `project.config`.

`dcp operations list` includes `verification_kind` for verification and delivery rows. A successful request may represent a precheck, a targeted rerun, a skipped check or an authorized exception. Inspect `reused_from_run_id` and `reuse_reason` on the full result and individual steps to trace reuse. A newer failed or unresolved authoritative attempt for the same commit and plan supersedes an earlier pass. A precheck or a targeted rerun never supersedes the authoritative verdict. `queue_wait_seconds` measures capacity admission time separately from command execution.

For an already authorized CI exception, `dcp land` accepts `--local-checks-json @checks.json` alongside `--skip-ci-reason`. The file is a JSON array of up to 32 reported checks. Each entry contains `command`, `result` and optionally `log_ref` and `commit_sha`. A supplied SHA must match the candidate. The server records the candidate SHA for each check. Keep secrets out of commands and use log references instead of raw logs.

```json
[{"command":"pytest -q tests/test_example.py","result":"passed","log_ref":"build-42/unit"}]
```

Reported checks are evidence only. DCP does not execute them or use them to grant permission. The board marks an exception without attached local evidence explicitly.

`dcp mirror list` reports `ahead_count`, `behind_count`, branch `relation` and the last synchronization outcome. Preserve local commits when a mirror is ahead or diverged. Automatic sync only advances clean fast-forwardable mirrors.

## Commands

| Command | Purpose | Subcommands |
| --- | --- | --- |
| `backup` | Snapshot one SQLite database and its reachable CAS objects | — |
| `restore` | Restore a verified snapshot to an offline state directory | — |
| `up` | Start or reuse a local api, worker pool and taskboard | — |
| `demo` | Walk through a failed and successful local delivery | — |
| `init` | Register this git repository and verify its current commit | — |
| `operations` | Inspect and manage the project operation queue | `list`, `wait-ready`, `cancel` |
| `project` | Manage registered projects | `lint`, `diff`, `explain`, `register`, `update`, `list`, `show`, `pause`, `resume`, `backup`, `init` |
| `status` | Show control plane health, queues, tasks & storage | — |
| `guide` | Show dynamic project collaboration guide and standard commands | — |
| `pr` | Read authoritative readiness gate | — |
| `verify` | Queue exact-commit verification | — |
| `schedule` | Manage recurring project schedules (e.g. daily/idle full test runs) | `list`, `upsert`, `delete` |
| `patrol` | Inspect current board health | `status`, `run` |
| `compound` | Manage solution cards and distill project evidence | `status`, `cards`, `collect`, `toggle`, `distill`, `curate`, `adopt`, `dismiss`, `backfill-proposals` |
| `deliver` | Low-level fenced delivery without task binding (prefer `land` for tasks) | — |
| `land` | Submit a task or governance candidate for verified delivery (recommended) | — |
| `task` | Multi-agent task dag & path-lease blackboard | `decision`, `add`, `show`, `update`, `list`, `consolidate`, `note`, `next`, `orchestrate`, `wait`, `context`, `claim`, `heartbeat`, `ack`, `release-paths`, `complete`, `cancel`, `requeue`, `block`, `unblock`, `escalate`, `evidence-wait`, `rebuttal`, `sync-github`, `progress` |
| `recover` | Lease expiry, uncertain cas resolution & storage prune | `expire-leases`, `resolve`, `prune` |
| `serve` | Run the authenticated http api & taskboard web ui | — |
| `worker` | Run local background worker pool | — |
| `runner` | Run cross-host pull runner against a remote core | — |
| `acceptance` | Independent multi-model batch acceptance review | `reconcile`, `status`, `pre-land-status`, `pre-land-purge`, `pre-land-worker`, `review-batch`, `award` |
| `mirror` | Manage local clean main mirrors and background fast-forward sync | `sync`, `list`, `register`, `unregister`, `install-daemon`, `uninstall-daemon`, `gc` |
| `hook` | Manage cross-host sessionstart workspace freshness guard hooks | `session-start`, `post-compact`, `guard-watch`, `task-watch`, `coord-watch`, `install`, `uninstall`, `status`, `inspect` |
| `worktree` | Standard short-lived worktree creation and garbage collection | `create`, `gc` |
| `doctor` | Check whether this checkout can deliver | — |
| `harness` | Low-level local CLI runner & discovery (prefer `agent` for subagents) | `detect`, `run` |
| `agent` | Orchestrate local subagents with permission inheritance & isolation (recommended) | `call`, `wait`, `runs`, `inspect`, `steer`, `cancel`, `gc`, `batch`, `list`, `whoami` |
| `notify` | Operator notification outbox | `status`, `list`, `test`, `claim`, `settle`, `reconcile` |
| `msg` | Send and read cross-task or direct-session coordination messages | `wait`, `request-release`, `send`, `inbox`, `read`, `reply`, `ack`, `check-window`, `reconcile` |
| `res` | Inspect shared resources and coordinate their leases | `list`, `acquire`, `renew`, `release`, `verify-fence` |
| `coord` | Run host relays, headless consumers and queued subagents | `dispatch`, `dispatch-status`, `dispatch-worker`, `relay`, `consume`, `install-service`, `doctor`, `setup-sidecar`, `install-hooks`, `uninstall-hooks` |
| `failures` | Query CI test failure history, attach notes and run fail-closed targeted reruns | `list`, `show`, `note`, `rerun` |

## Creating worktrees

```sh
dcp worktree create <TASK_ID> --worktree-dir .worktrees
dcp task claim --id <TASK_ID> --harness <HARNESS> --worktree --no-hydrate
```

Both commands create a checkout from the canonical branch and apply the primary checkout's [worktree settings](configuration.md#worktree-location-and-hydration). Use `--worktree-dir` to override the parent for this invocation. The create command also accepts `--root` as an alias. Use `--no-fetch` to reuse the local canonical ref or `--mirrors-file` to select a local registry.

The JSON receipt includes `worktree_path` and a `hydration` object. The `copied` list includes full copies made by explicit fallback. The `cow_cloned` and `shared` lists report successful clones and read-only links. Check `skipped` for entries with `path` and `reason` before using the checkout. Skipped paths do not fail creation. With `--no-hydrate`, the configured parent still applies, all four lists are empty and `disabled` is true.

For a claim, use the bare `--worktree` flag to create and bind a new checkout. Passing an existing path to `--worktree` only binds that checkout and rejects creation options, including `--no-hydrate` and `--no-hooks`.

Each new checkout gets a numeric `port_slot`. After hydration, DCP runs the optional [machine-local setup command](configuration.md#machine-local-worktree-hooks-and-ports). Use `--no-hooks` to skip setup while keeping hydration and port allocation. The receipt includes the hook environment in `env` and the outcome in `hooks.setup`.

If setup fails, DCP exits nonzero and keeps the checkout and slot. The JSON error on stderr includes the stage, exit code, up to the last 4096 bytes of stderr and a timeout indicator when applicable. A failed claim setup leaves the lease active. Run the read-only `next_action` to verify the original task and owner. In a separate verified checkout, use `recovery.bind_in_verified_checkout` to bind the active claim. Continue there or use `dcp task requeue --bound --id <TASK_ID>` there to release the matching lease.

### Collecting worktrees

```sh
dcp worktree gc --project <PROJECT_ID> --dry-run
dcp worktree gc --project <PROJECT_ID> --apply
```

Inspection is the default. It runs no hooks and changes no reservations. Check each entry in `projects[].linked_worktrees` for eligibility, `port_slot`, `env` and `hooks.teardown`. Older worktrees without a slot get one only if teardown needs it.

With `--apply`, DCP runs teardown immediately before removing each eligible checkout. Failure leaves that checkout and slot intact, records `remove_error` and continues with the other candidates. Use `--force` to proceed after a teardown failure or `--no-hooks` to skip teardown. Both options leave the usual Git removal safeguards in place. If another lifecycle operation holds the checkout lock, DCP skips removal even with `--force`. Check for running services yourself when bypassing teardown.

Successful `dcp land` records the exact landed commit SHA in the linked worktree's Git admin directory (`dcp-landed.json`), so `dcp worktree gc --apply` can recognize clean squash-merged checkouts (`landed_exact_head: true`) after a short grace window (default 10 minutes, configurable via `DCP_WORKTREE_LANDED_GRACE_SECONDS`, preserving recently squash-merged worktrees safely) without waiting for `stale_commits`, while any new commit or dirty edit revokes eligibility. When a claimed linked worktree has no local `dcp-landed.json`, GC performs one read-only batch task-state lookup per project against DCP Core (degrading safely to conservative retention when offline) and reclaims clean `done` worktrees past the server completion grace window only when their `HEAD` matches the delivered commit (or has zero unmerged commits), as well as clean `cancelled` worktrees with zero unmerged commits. During removal, DCP re-verifies `HEAD`, cleanliness, and claim identity inside the checkout lock before running teardown, safely stages Git-ignored heavy directories (such as `.venv` and `node_modules`) out before `git worktree remove`, rolls them back if removal fails, removes newly emptied single-level wrapper parent directories, and sweeps stale unlinked orphan or trash directories under the configured worktree root. `dcp mirror sync --all` (used by the background mirror daemon) also runs throttled safe worktree GC every 6 hours by default (override with `DCP_AUTO_WORKTREE_GC_INTERVAL_SECONDS`, set `0` to disable, or pass `--no-auto-gc`) and prunes expired unlocked `.json` session files older than 7 days under `workspace-guard/sessions/` while preserving `.lock` anchors.

Use `dcp failures list --project <PROJECT_ID> --status open --last-outcome failed` to filter active failure cases by their most recent observed outcome (`passed`, `failed`, `unknown`, or `interrupted`). [CI test failure history](../guides/test-failure-history.md)

`dcp doctor` includes read-only `local_storage` diagnostics covering free disk space, registered project worktree and orphan counts, and local daemon repository packfile counts, surfacing actionable `advisories` without failing unrelated delivery checks.

## Run a local harness

```sh
dcp harness run --harness codex --prompt "Summarize the changes in this checkout"
dcp harness run --harness claude --permission workspace_dev --model sonnet --workdir . --timeout 300 --prompt-file task.txt --json-schema response.json
```

Choose a registered name or alias with `--harness` and supply exactly one of `--prompt` and `--prompt-file`. Input files use UTF-8. The working directory defaults to the current directory. The harness supplies its default model and timeout (normally 600 seconds). An optional `--json-schema` file contains a JSON object. DCP extracts the structured response and checks required keys.

`--permission` accepts `readonly` (default), `workspace_dev`, `workspace_full` or `inherit` (inherits the detected caller session's permission tier, bounded by the local ceiling and `DCP_CALLER_PERMISSION`). Requests above the [local ceiling](configuration.md#machine-local-harness-permissions) fail before launch. Add `--clamp-permission` to run at the ceiling instead. The command uses the local registry without a Core connection or database. The selected harness may contact its model provider.

Success prints a JSON receipt with `harness`, `requested_permission`, `effective_permission`, `ceiling`, `clamped` and `payload`. Errors go to stderr. An uncertain timeout returns exit code 6. Check for side effects before retrying.

## Invoke and orchestrate subagents

```sh
dcp agent whoami
dcp agent list --no-probe
dcp agent call --model gemini-4-neon-high --workdir . --prompt "Verify edge cases"
dcp agent call --model gemini-4-neon-high --isolation scratch --bg --prompt "Run isolated experiment"
dcp agent call --model gpt-6.3-astra --isolation worktree --bg --prompt "Implement module patch"
dcp agent wait r-12345678 --any --timeout 120
dcp agent call --resume r-12345678 --prompt "Address review findings in the same worktree"
dcp agent runs --limit 10
dcp agent cancel r-12345678
dcp agent gc --dry-run
dcp agent batch --spec tasks.json --max-concurrent 3 --fail-fast
dcp agent call --harness codex --model gpt-6.3-astra --effort high --workdir . --prompt-file task.txt --dry-run
```

`agent call` wraps local harness CLIs with unified permission inheritance, model-to-harness routing, durable `Run` records and normalized JSON receipts.

- **Permission inheritance (`--permission inherit`, default)**: detects the active parent session's permission tier (Codex `turn_context`, Antigravity project/global/CLI config, Claude hook cache/settings, or `workspace_dev` fallback) and passes it through directly unless an explicit `max_permission` ceiling is configured in `~/.config/dcp/harnesses.toml`. A lower-privilege parent session cannot escalate a child agent, and nested calls enforce a bounded `DCP_CALL_DEPTH` (default 2) with attenuation-only `DCP_CALLER_PERMISSION`.
- **Target resolution**: pass `--model` (auto-inferred via `harnesses.toml` `models` or built-in model patterns), `--harness` + `--model`, or `--target` (an `[agents.<name>]` alias, reviewer profile, or `<harness>:<model>[@<effort>]`). Explicit models never silently fall back unless `--allow-fallback` is passed.
- **Run lifecycle, isolation & context hygiene**: every non-dry-run invocation creates a durable local run under `$DCP_STATE_DIR/agent-runs/<run_id>/`. Use `--isolation none|scratch|worktree` for zero-collision parallel execution (`worktree` receipts include `worktree.changed_files`, `worktree.diff_stat` and `worktree.diff_file`). Pass `--bg` to detach in an independent process group and harvest with `agent wait [--any] [--timeout SEC]`, inspect live or reconciled state with `agent runs`, continue the exact session/workdir with `agent call --resume <run_id>`, terminate process groups cleanly with `agent cancel`, or clean up finished runs with `agent gc` (which protects dirty or unmerged worktrees unless `--force` is passed). Use `agent batch` for bounded-concurrency fan-out built on the same `Run` engine. Full output is written to `artifacts.response_file` while stdout truncates above `--max-response-chars` (default 16000). Headless Antigravity tool denials that produce an empty response fail loudly with `tool_permission_denied`.

## Local harness discovery and preflight

`dcp harness detect` lists installed CLI agents with executable path, version, model family and authentication status. It runs locally without a database or Core connection. Use `dcp harness detect --json` for the `harnesses` inventory and `recommendations` by author family. Use `dcp harness detect --print-toml` for pasteable machine-local harness tables and, when multiple families are detected, complementary reviewer suggestions. The two output flags are mutually exclusive. Discovery never edits configuration.

On the execution host, `dcp doctor` checks configured harnesses and reviewers. The `:auth` checks include a status, detail and fix hint. Missing executables and missing or rejected credentials fail preflight. Unknown status calls for manual verification. The checks use no model tokens. See [CLI presets and authentication](../extending/harnesses.md#detect-installed-cli-agents).

## Exclusive claim exceptions

Ordinary workers use the standard claim from `dcp guide`. When a project
explicitly permits an exception, the claim command accepts
`--exclusive-paths` for the smallest required file or directory. The CLI
checks `path_capabilities.exclusive_requests` before submitting an explicit
request. A false or missing value stops that request. A true value means
the project has configured exceptions. Only the server can approve the
specific paths. Inspect the claim receipt before relying on a reservation.

For a project that permits `src/generated` under
[`tasks.exclusive_path_prefixes`](configuration.md#exceptions-for-exclusive-claims),
an operator can reserve a single generated file for a task.

```sh
dcp task claim --id <TASK_ID> --harness human --worktree --exclusive-paths src/generated/index.py
```

Release it from the bound worktree when the task no longer needs the hold.

```sh
dcp task release-paths --id <TASK_ID> --paths src/generated/index.py
```

Release leaves the task plan intact. A lease never replaces authorization
for a protected change. For a shared external service, use the project's
[resource coordination](../guides/coordination.md).

## Operator decisions (`task decision`)

The `task decision` subcommand supports two input modes depending on the open decision card:

- Use `--action <action>` for non-questionnaire arbitration decisions (such as `rework_arbitration` or `waive_pre_land`), matching the `next_action` emitted by `task context`:
  ```sh
  dcp task decision --id <TASK_ID> --decision-id <DECISION_ID> --action requeue
  ```
- Use `--answer` (repeatable, or `--answers`) for structured questionnaire decisions created with `task escalate --question ... --option ...`:
  ```sh
  dcp task decision --id <TASK_ID> --decision-id <DECISION_ID> --answer '{"question_id":"<QUESTION_ID>","option_id":"<OPTION_ID>"}'
  ```

## Verification, schedules and snapshots

### Waiting before submission

```sh
dcp operations wait-ready --project <PROJECT_ID> --task <TASK_ID> --timeout 300 --poll-interval 5
dcp operations wait-ready --project <PROJECT_ID> --task <TASK_ID> --task <OTHER_TASK_ID> --min-free-cpu 2 --min-free-memory-mb 4096
```

Use shell `&&` to run `dcp land --wait --project <PROJECT_ID> --task <TASK_ID> --commit <SHA>` only after a successful wait.
The project must be active with an empty operation queue. Repeat `--task` to wait until every named task has no queued, running or cancellation-pending delivery.
Other running tasks can continue while the service reports spare CPU and memory. The default requires some of each.
The second example waits for at least 2 CPU cores and 4096 MiB of free memory. CPU thresholds may be fractional.
The command reads cached capacity from the service and reserves no resources. Normal admission checks still apply at submission.
A timeout exits with code 5 and reports the last blockers. Missing capacity or incomplete evidence also exits nonzero.
Use a connected service that reports capacity, since standalone database access cannot establish available host capacity.

### Cancelling and superseding operations

```sh
dcp operations cancel --operation <OP_ID> --project <PROJECT_ID> --reason "Superseded by newer commit"
dcp land --wait --project <PROJECT_ID> --commit <SHA> --task <TASK_ID> --supersede <OP_ID>
```

`dcp operations cancel --operation <OP_ID>` requests cancellation with `cancel_source: "user_stop"` (and optional `--reason`). A `queued` operation transitions immediately to `cancelled`; a `running` operation transitions cooperatively to `cancel_requested` and returns a `follow_up_command` to poll `dcp status --project <PROJECT_ID> --operation <OP_ID>`. When a task already has an active delivery operation, `dcp land` exits with code 4 (HTTP 409) and includes the active `operation_id` and `next_action`; pass `--supersede <OP_ID>` on `dcp land` to supersede that active delivery operation with a new candidate.

`dcp verify --aggregate nightly --commit <SHA> --no-reuse` requests a fresh run and generates a new operation ID. To retry the same submission after a lost response, supply the same explicit `--operation-id` and arguments. With reuse enabled, workers can wait for an identical in-flight plan for the same project and commit and reuse passing evidence.

`dcp schedule upsert --id nightly --kind verify --window-start 23 --window-end 5 --tz-offset 0` schedules verification on the project's default branch (note: `--tz-offset` defaults to `8.0` if omitted; pass `--tz-offset 0` for UTC). Use `--branch` to select another branch. Supported kinds are `verify`, `patrol`, `observe_pr`, `flush_wakes` and `git_backup`. Omit both window boundaries for unrestricted hours. Supplying just one is a validation error.

`dcp serve --host ::1` binds IPv6 loopback. A bracketed literal is also accepted, for example `dcp serve --host '[::1]'`. Open the UI using brackets around the address in the URL. To verify GitHub webhooks with HMAC-SHA256, pass `--webhook-secrets-config <PATH>` (a JSON/TOML `project_id -> secret` map) or set `DCP_WEBHOOK_SECRETS_JSON` when starting `dcp serve` (the config file overrides matching project entries from the environment variable). [GitHub webhooks](../guides/github.md#webhooks-optional)

To separate hot verification scratch from the durable SQLite state database and CAS directory, configure `--workspace-dir` (`DCP_WORKSPACE_DIR`, defaults to `<db_dir>/workspaces`), `--capacity-db` (`DCP_CAPACITY_DB`, defaults to `<db_dir>/host_capacity.sqlite3`), and `--warm-pool-size` (`DCP_WARM_POOL_SIZE`, integer >= 0). When `--warm-pool-size` / `DCP_WARM_POOL_SIZE` is unset, `dcp serve` auto-scales warm worktrees per project to `min(max(2, workers), 8)` while one-off local commands keep the default `2`. Host capacity disk headroom checks automatically monitor `--workspace-dir`. Pass the same `--workspace-dir` / `--capacity-db` flags (or environment variables) to `serve`, `worker`, `status`, and `recover` so local inspection and cleanup target the same scratch volume:

```sh
dcp --db <DB_PATH> serve --workers 8 --workspace-dir /srv/dcp/workspaces --capacity-db /srv/dcp/host_capacity.sqlite3 --warm-pool-size 8
dcp --db <DB_PATH> status --workspace-dir /srv/dcp/workspaces --capacity-db /srv/dcp/host_capacity.sqlite3
dcp --db <DB_PATH> recover prune --workspace-dir /srv/dcp/workspaces --capacity-db /srv/dcp/host_capacity.sqlite3
```

Backup snapshots contain the selected SQLite database and its reachable CAS objects. Restore installs them together into an offline directory as `state.sqlite3` and `state.cas/`. [Backup and restore](../operations/backup-and-restore.md)

## Compound settings and summary language

`compound toggle` updates project-level and compound-level human summary language settings (canonicalized BCP-47 tags such as `en` or `zh-CN`):

```sh
dcp compound toggle --project-summary-language zh-CN
dcp compound toggle --summary-language ja
dcp compound toggle --clear-summary-language
```

Effective summary language follows strict precedence: `compound.summary_language` → `project.summary_language` → `en`. Use `--clear-summary-language` (or `dcp compound toggle --summary-language none`) to remove the compound-level override and inherit `project.summary_language`, and `--clear-project-summary-language` (or `dcp compound toggle --project-summary-language none`) to reset the project language back to `en`.

## Messages and relay operation

```sh
dcp msg send --to-task T-2 --from-task T-1 --harness codex --from-model writer --to-model reviewer --to-host build-host --claim-token <TOKEN> --strict-sender --kind review_request --body "Review the acceptance evidence"
dcp msg wait --reply-to <MESSAGE_ID> --kind reply --timeout 60
dcp msg reconcile --id <MESSAGE_ID> --outcome failed --detail "Recipient checked the session"
dcp coord relay --host-id build-host --max-iterations 2
dcp coord install-service --backend systemd --host-id build-host --dry-run
dcp coord consume --harness http_llm --model reviewer --kinds review_request --max-hops 3 --once
dcp coord dispatch --project demo --to-host build-host --to-harness codex --workdir /srv/work/demo --prompt "Review the changes" --permission readonly --id review-1
dcp coord dispatch-worker --project demo --allowed-root /srv/work --host-id build-host --harness codex --max-concurrent 2 --once
dcp coord dispatch-status --project demo --id review-1
```

The send flags `--to-model` and `--to-host` set the API fields `target_model` and `target_host_id`. Strict sender verification requires an active claim token for the sender task or the matching harness and owner session. Wait filters replies by the original message ID and optionally by kind. After checking an uncertain wake, reconcile with `delivered`, `failed` or, for a still-eligible pending message, `retry`.

A bounded relay exits with code 6 when its result is uncertain. A user service can supervise it through `launchd`, `systemd` or `antigravity-sidecar`. The opt-in consumer starts a stateless read-only harness invocation for each matching request. A stable reply ID derived from the original `message_id` prevents duplicate replies, and the hop limit bounds reply chains. [Worker coordination](../guides/coordination.md)

For dispatch, supply `--prompt` or a UTF-8 `--prompt-file`. Optional `--to-model`, `--to-host` and `--from-task` select the model, pin the host and record the caller. The runner timeout (`--timeout`, default 600 seconds) is independent of `--wait [SECONDS]` (default 600 when present). A wait timeout exits 5 and leaves the dispatch active. A completed wait exits 0 for success, 1 for failure or cancellation and 6 for an uncertain outcome. Use `dispatch-status` to retrieve the full output.

The worker requires at least one `--allowed-root`. Repeat it or `--harness` to allow multiple directories or harnesses. The worker checks the resolved directory and the host's `max_permission` before launch. Choose `readonly` (default), `workspace_dev` or `workspace_full`. Only `--clamp-permission` permits a downgrade. Use `--once` for one batch or `--poll-seconds` (default 3) with optional `--max-iterations`. [Dispatch examples and safeguards](../guides/coordination.md#dispatching-headless-subagents)
