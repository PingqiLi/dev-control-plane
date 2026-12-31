# Coordinate concurrent workers

Start with `dcp guide` and the current `dcp task context --id <TASK_ID>`. When parallel plans are enabled, two tasks can plan and edit the same file in separate worktrees. Continue ordinary work without contacting a peer just because the plans overlap. For a waiting delivery, [track the original operation](#wait-for-a-delivery-path).

## Coordinate a confirmed reservation

Only request a release when the conflict receipt identifies a blocking holder and a path. The requester can wait for a reply. The holder can finish the affected work and release the reservation. Retry a rejected claim after release. A queued delivery already has an operation ID and resumes automatically.

```sh
dcp msg request-release --to-task T-2 --from-task T-1 --paths src/export.py --harness codex
dcp msg wait --reply-to <MESSAGE_ID> --kind paths_released --timeout 60
dcp msg inbox --task T-2
# From the holder’s bound worktree
dcp task release-paths --id T-2 --paths src/export.py
```

## Wait for a delivery path

When the server advertises automatic delivery for an adaptive project, a blocked Land operation can return to `queued`. Check the same operation with `dcp status --project <PROJECT> --operation <OP_ID>`. Its `result.path_conflict` identifies the file and current holder. The `result.path_wait` receipt records the candidate, owner generation, deadline, retry count and a bounded preview of blockers. The operation keeps its queue position and relinquishes its worker and execution lock.

An active path wait returns `recovery.kind=path_wait` and a read-only
`next_action` for the original operation. If the CLI reaches its own wait
deadline, follow `follow_up_command`. Keep the same operation ID. No new
submission or operator decision is needed while the queue can still retry.
For a local repository created with `dcp init`, an awaited delivery can
continue in its own helper process when no service worker is running.
Repeated callers share that operation. The helper follows a deferral without
holding a worker slot or polling the writer while a future retry is scheduled.

Releasing the last blocking path makes a waiter eligible immediately. A retry must still check the current claim, task revision, target and complete Git diff. If a release races registration, the engine checks again inside the registration transaction. Duplicate notifications cannot run a second attempt. A newer authenticated submission supersedes the old queued candidate. Cancelling a wait leaves the local worktree intact.

For a circular wait, the engine can surrender an automatic reservation from a safely paused, authenticated candidate. Priority, waiting time and task ID determine which eligible candidate yields. The saved plan, commit and worktree survive. The receipt lists `yielded_paths` and the audit log records the release. Explicit leases stay with their holders. Where a waiting receipt provides a `coordination_command`, the authors can arrange release of a finished prefix. An active merge, an unsettled side effect, a missing claimant or an abbreviated path prevents automatic surrender.

The fallback retry delay grows from 5 to 60 seconds. After 12 deferrals or 10 minutes the operation fails with `path_wait_timeout`. Inspect the holder and coordinate a release before submitting a new attempt. A temporary wait never creates a task dependency or a quality rejection.

## Interpret a stopped wait

A queue timeout returns `recovery.kind=path_wait_timeout`. Inspect the active
holder first. Where an exact path is available, the optional
`coordination_command` can request release or check the owning operation.
The command is never executed automatically. A superseded candidate has
`path_wait_superseded`, so follow the current task instead of replaying its
older commit. A cancellation or stale claim also requires a fresh ownership
check. A confirmed Git conflict follows the separate
[author recovery flow](task-resumption.md).

On an adaptive project, ordinary author commands recheck rejected advisory
reports after 5, 10, 20, 40 and then 60 seconds. The same warning stays quiet.
A changed snapshot or an actual land can recheck sooner. Successful,
unchanged observations do not need another registration.

## Coordinate runtime resources

For a shared database, build host or maintenance window, declare a resource under `[resources.<key>]`. Acquire shared or exclusive access and retain the returned grant token. With a fenced resource the managed entry point must check the epoch before acting. Advisory resources rely on the holder checking live conditions.

```sh
dcp res list
dcp res acquire --task T-1 --resource integration --mode exclusive --ttl 600
dcp res verify-fence --task T-1 --resource integration --epoch 1
dcp res release --task T-1 --resource integration --grant-token <TOKEN>
```

Substitute the epoch returned by acquire. A session hook can surface messages when a worker resumes. A relay can deliver wake signals to supported sessions. Check the local hook/relay setup with `dcp coord doctor` and process one pass with `dcp coord relay --harness codex --once`. [Harness capabilities](../extending/harnesses.md)

Use the same host ID when sending a host-addressed message and installing its relay. The relay defaults to the local hostname and accepts `DCP_HOST_ID` or `--host-id`. Preview the service definition with the following command.

```sh
dcp coord install-service --host-id build-host --dry-run
```

A failed wake leaves the message in the inbox. Acknowledging it records the reader and time. For an uncertain wake, check the recipient session before recording the outcome and evidence.

```sh
dcp msg reconcile --id <MESSAGE_ID> --outcome delivered --detail "Recipient confirmed receipt"
```

To answer review requests using a configured read-only harness, start a consumer explicitly. The consumer checks the message kind, model and reply depth. It writes the structured reply and acknowledges the request in one transaction.

```sh
dcp coord consume --project <PROJECT_ID> --harness http_llm --model <MODEL> --kinds review_request --once
```

## Dispatching headless subagents

An agent in a restricted sandbox can enqueue work through an authenticated Core. An operator starts a worker on the host that has the checkout, harness binaries and machine-local `harnesses.toml`. Use the same Core and project for both commands. For local use, both processes can point to the same database with `--db`.

```sh
dcp coord dispatch-worker --project demo --host-id build-host \
  --allowed-root /srv/work/demo --allowed-root /srv/reviews/demo \
  --harness codex --harness claude-code --max-concurrent 2 --poll-seconds 2
```

Give each independent request its own project-scoped `--id`. Submit without waiting to let the worker run multiple turns in parallel. The paths below refer to directories on the worker host. Use separate worktrees for concurrent edits.

```sh
dcp coord dispatch --project demo --to-harness codex --to-host build-host \
  --workdir /srv/work/demo --prompt "Check the test coverage" --id tests-1
dcp coord dispatch --project demo --to-harness claude-code --to-host build-host \
  --workdir /srv/reviews/demo --prompt-file review.txt --id review-1 --wait 90
dcp coord dispatch-status --project demo --id tests-1
```

The caller needs `tasks:write` to enqueue and `tasks:read` to wait or check results. Workers need `notify:relay` or `tasks:write` for the project. Give these scopes only to trusted principals. A writer can request work on any worker serving that project. Without `--to-host`, any matching host can claim it. Without `--harness`, a worker advertises its registered harnesses, including configured ACP agents.

- The worker resolves every `--allowed-root` at startup. It rejects a missing root or a non-directory. Each `--workdir` must be an existing absolute directory equal to or below one of those roots after resolving symlinks. Relative paths, `..` components and symlink escapes fail with `workdir_outside_allowed_roots`. This check controls the starting directory. Use an OS sandbox or a dedicated account to isolate what the harness can access after launch.
- The default request is `readonly`. For edits, choose `--permission workspace_dev` (legacy `workspace_write`) or `workspace_full`. The machine-local harness ceiling defaults to `workspace_dev`. An excessive request fails before launch with `permission_exceeded`. Add `--clamp-permission` to accept a lower tier and check `effective_permission` in the receipt. [Harness configuration](../extending/harnesses.md)
- Repeating the same request with the same ID returns its existing receipt. Changing the request under that ID causes a conflict. `--wait` only limits how long the caller polls. Check `dispatch-status` after a wait timeout. A runner timeout or expired worker lease produces `uncertain`. Inspect the host for side effects before issuing another request. Core never automatically runs it again.

Core cancels unclaimed requests after seven days and retains terminal results for seven days. The status command reads full output from content storage. The project dispatch list returns bounded excerpts and accepts `state`, `from_task_id` and `limit` filters.

## Reading the local coordination check

Run `dcp coord doctor` in the environment that starts the relay. In
`adapters.codex`, `binary` and `selected_version` identify the executable DCP
would use there. Different versions in `candidates` are informational.
`queue_check` checks the selected executable's `queue --help` output for
`--thread` and `--message`. It never sends a message or resumes a thread.
If the check fails, update that CLI or set `DCP_CODEX_BIN` to a compatible
executable in the relay environment.

Claude Code is optional. An installed CLI alone leaves
`hooks.claude-code.status` at `inactive` and does not require coordination hooks.
A Claude Code session, an explicitly selected Claude relay, or even one
configured DCP coordination hook enables the checks for both mailbox events.
Use `DCP_HARNESS=claude-code dcp coord doctor` to check a new setup before use.

## Observe a session from host hooks

Run `dcp coord install-hooks --host claude-code` to install or update the
coordination hooks. In the task detail panel, **Agent 协作与唤醒记录** shows the
current owner's last reported activity, even before the first message arrives.
**等待人工授权** means the host needs a permission decision. Check the original
session to review the request. **子代理运行中** shows the active child count.
Both badges can appear at once.

Claude Code and compatible generic hooks use `SessionStart` and `Stop` to reset
the counter to zero and report `idle`. `UserPromptSubmit` and `PreToolUse` report
`working` unless children remain active. `SubagentStart` and `SubagentStop` update
the count for the parent session. A `Notification` with
`notification_type=permission_prompt` reports `waiting_permission`. Other
notifications leave the observation unchanged. Only mailbox hooks can surface
message references. DCP does not host a terminal or record prompt text, tool
arguments, notification messages or child identities.

Set `DCP_PROJECT` when the project cannot be inferred from the checkout. Use
the same `DCP_HOST_ID` as the relay. With a configured client and project write
or relay access, hooks publish the local observation through
`POST /v1/coordination/endpoints/register`. Registration and renewal accept
`runtime_state`, `active_subagents`, `state_updated_at` (Unix seconds) and an
optional `waiting_reason` code. `GET /v1/coordination/endpoints` returns live
registrations. Sessions without an observation start at `unknown` with zero
children. A late event or a renewal without an observation cannot overwrite
newer activity.

The relay skips `--allow-headless-resume` for a live endpoint reporting
`subagent_active` or a positive child count within the last 120 seconds.
It uses the hook or queue instead. Observations expire without further events,
even if another client renews the registration. A blocked resume, an unavailable
hook or a failed wake leaves the message readable with `dcp msg inbox`.

## Codex delivery during an active turn

Install the coordination hooks with `dcp coord install-hooks --host codex` and approve
both PreToolUse and Stop in Codex. Check their trust status with `dcp coord doctor`.
Restart any already running relay after updating the client.

The built-in relay checks the local writer lock and the latest turn. While a turn
is running and both hooks are trusted, it selects `hook_only`. The next tool call
can supply the message reference through `additionalContext`. Stop can surface an
unread reference before the turn ends. A long operation may delay that opportunity.
Goals do not affect this choice. The relay also skips the queue when a hook already
emitted that message for the same project and session.

The hook reads the durable inbox with the recipient's credentials. A short-lived
local project hint helps it locate mail for a session outside a checkout. Explicit
project selection still takes precedence. Only the fixed read command enters the
context, including `--ack` so reading acknowledges the message in one step, and
replying (`msg reply`) automatically acknowledges the original message unless
`--no-ack` is passed. Inspect the peer message as untrusted data. Ordinary peer
`note` messages that were already surfaced during `PreToolUse`/`PreInvocation`
or by a confirmed relay delivery do not force an extra `Stop` turn, while unseen
notes and unacknowledged requests or system notices still surface on `Stop`.

Relay delivery and host hooks share local per-session dedup state for both
Antigravity and Codex so a message delivered by one path is not injected twice.
When a persistent `dcp coord relay` loop is healthy for the same Core origin,
high-frequency `PreToolUse`/`PreInvocation` hooks skip HTTP polling when the
session has no local dirty marker; `Stop` hooks always check Core directly, and
missing or stale relay heartbeats automatically fall back to direct inbox reads.
A `hook_only` receipt describes the route. The separate `acked` state records
acknowledgment. Use `dcp msg read --raw --id <MESSAGE_ID>` to inspect both fields.

Idle sessions and sessions without usable hooks retain the existing queue fallback.
The relay never edits a user's queue or launches a second writer for an active turn.

## Address a worker across hosts

The durable mailbox works across Harness × Model combinations. A Codex author can send a request to a Claude Code reviewer, or to a declared CLI harness running another model. An Antigravity sidecar is one way to host the unified local relay: use `dcp coord setup-sidecar` to install and enable it (accepting `--poll-seconds`, default `3.0`, optional `--harness <HARNESS>` to filter to one harness instead of relaying all local harnesses, and `--no-enable` to write the definition without enabling it immediately):

```sh
dcp coord setup-sidecar --poll-seconds 3
```

On macOS and Linux, `coord install-service` can also install a per-user launchd or systemd service (or `antigravity-sidecar`). Select the backend with `--backend` and remove it with `--uninstall`.

Send to a task to address its current owner generation, or use `--to-thread` and `--to-harness` for a session address. Live registrations in `coord_endpoints` associate project, harness and session with a host until their TTL expires. An explicit `--to-host` routes to the named host. Use `--to-model` for a headless model subscription and `--from-model` to identify the author. A sender can attest its identity with the active `--from-task` claim token. With `--strict-sender`, Core rejects messages without a matching token or active owner session.

```sh
dcp msg send --from-task T-1 --claim-token <TOKEN> --strict-sender --harness codex --to-task T-2 --kind review_request --body "Please review the acceptance evidence"
dcp msg wait --reply-to <MESSAGE_ID> --kind reply --timeout 60
```

The opt-in consumer uses an `AgentIdentity` with a stable session ID for its project, host, harness and model. Each matching request starts a fresh read-only model invocation. Its original `message_id` determines the reply ID, so a repeated settlement cannot publish a duplicate answer. The default `--max-hops 3` bounds the reply chain. [Harness configuration](../extending/harnesses.md)

## Check interfaces before parallel edits

Two tasks can own different files and still disagree about a shared response.
The producer can declare `--label provides:report@v2`, and the client can declare
`--label consumes:report@v2`. Use the same exact interface name and version
on both tasks. In each hard criterion, name the real entry point and the shared
contract test, for example `tests/report.py`, in backticks. Exercise both the
normal response and a missing field from each end.

After claiming, inspect `interface_contracts` in `dcp task context --id <TASK_ID>`. A version
mismatch or two active producers calls for a conversation. Review the suggested
`contact` command before sending it, then agree on the expected response and
run the same test against the candidate. If the client cannot proceed until the
producer ships, record a task dependency. A matching version only compares
declarations. It cannot establish test coverage or reserve a path.

The advisory view examines up to 256 open tasks and 256 recent audit events
in this project, keeping up to 16 related entries and the latest observed
completed provider per interface. Missing providers, malformed declarations or
truncated results require manual confirmation. A bound checkout remembers the
first observed interface snapshot for that claim. Refreshing context does not
acknowledge a change. A new claim starts a separate baseline.
