# HTTP API

Authenticated clients send `Authorization: Bearer <token>` and JSON request bodies. Principals have both a set of allowed projects and named scopes. Examples below use `{p}` for a project, `{t}` for a task and `{op}` for a URL-encoded operation ID.

| Method and route | Required scope | Result |
| --- | --- | --- |
| GET /health | unauthenticated (loopback / reverse-proxy healthcheck) | Core liveness, plugin list, writer epoch and storage summary |
| GET /v1/projects | projects:read | Projects visible to the principal |
| POST /v1/projects/{p}/webhooks/github | HMAC-SHA256 (`X-Hub-Signature-256`) | Signed GitHub issue, PR and check webhook ingestion |
| GET /v1/projects/{p}/guide | tasks:read | Current project workflow (with a files query, projects:read for policy explanation) |
| GET /v1/projects/{p}/tasks/next | tasks:read | Ready candidates |
| GET /v1/projects/{p}/tasks/{t}/context | tasks:read | Task context. The author view supports an optional compact path summary. |
| POST /v1/projects/{p}/tasks/{t}/claim | tasks:write | Owner generation, token and claim receipt |
| POST /v1/projects/{p}/tasks/{t}/path-observations | tasks:write, plus tasks:read for presentation | Report an advisory worktree snapshot or request new checks for the current author |
| POST /v1/projects/{p}/verify | verify:run | Verification for a specific commit |
| POST /v1/projects/{p}/land | deliver:submit | Delivery operation receipt |
| GET /v1/projects/{p}/operations/{op} | operations:read | State, version and result |
| POST /v1/projects/{p}/operations/{op}/resolve | operations:resolve | Versioned settlement with evidence |
| POST /v1/runners/claim, /v1/runners/heartbeat, /v1/runners/report | runner:execute | Pull-runner claim, renewal and result |

Submit land with `commit_sha`, and for claimed work include `task_id` and `claim_token`. Source repository paths come from protected project configuration. HTTP 202 acknowledges asynchronous submission. Retain the operation ID and read its status until it settles. For `uncertain`, reconcile external state before posting `expected_version`, `outcome` and an `evidence` object. [Settlement procedure](../concepts/delivery-and-settlement.md)

Read or settled mutation responses generally return 200, and creation may return 201. A malformed request, missing credential, insufficient permission or absent entity can produce 400, 401, 403 or 404 respectively. On a 409 conflict or 412 precondition failure, refresh the relevant claim, spec or operation version. A busy database can return 503 with `Retry-After: 2`. Preserve operation identity when checking an ambiguous write. [Route definitions](../../src/dcp/server/app.py) · [Scope definitions](../../src/dcp/core/auth.py)

## Optional exclusive claim paths

Omit `exclusive_paths` for ordinary development. When
`path_capabilities.parallel_paths` is true, overlapping task plans neither
acquire a lease nor block each other.

For an approved exception, check `GET /v1/projects/{p}/guide?compact=true`.
Proceed only when both `path_capabilities.parallel_paths` and
`path_capabilities.exclusive_requests` are true. The response advertises
support without disclosing the permitted paths. The claim POST validates
each literal repository-relative file or directory in `exclusive_paths`
against [the current project policy](configuration.md#exceptions-for-exclusive-claims).
One disallowed path prevents the entire acquisition.

Before relying on exclusivity, confirm the normalized paths in
`task.context.claim_exclusive_paths` and `task.reserved_paths` in the claim
receipt. Older servers can ignore unknown request fields. A client that
does not receive confirmation must inspect the task before proceeding.
The CLI checks this automatically for explicit requests. A successful CLI
receipt includes `exclusive_paths` even when creating a worktree.

Use `POST /v1/projects/{p}/tasks/{t}/release-paths` with `claim_token` and
`paths` to surrender a reservation. Check `task.reserved_paths` for remaining
holds. The task plan and permission checks are independent of that release.

## Author context

The CLI, automatic worktree claim and unattended dispatcher request
`GET /v1/projects/{p}/tasks/{t}/context?view=author&paths=lean`. Under
adaptive parallel paths (`path_mode = "adaptive"` with `parallel_paths = true`),
`context.paths` omits ordinary adaptive code paths to avoid file-list anchoring
and lists only paths requiring explicit declaration (protected, sensitive, or
outside `adaptive_paths`; legacy pre-parallel claims retain their full plan,
while explicit parallel leases remain solely in `context.exclusive_paths`).
Other modes retain the full planned list in `context.paths`, and `?full=true`
always retains the full `owned_paths`. Project rules still control changes
outside that list. Verification, acceptance, interface and experience-card
checks retain their own references to relevant files.

An explicit reservation still held by this author appears in
`context.exclusive_paths`. Ordinary parallel claims omit this field.
Check the claim receipt for reservations retained under earlier policies.

Where a planned path can block a claim, `context.path_conflict` gives the requested path, the
holder task ID, the reason and a suggested release request. If a parent or
child path is held, `held_path` identifies the reservation to request.
The command is a suggestion. Receiving a release notification still
requires checking availability. Deliberately released paths remain in
the plan without generating requests to reclaim them.

New clients add `read_intent=preview` for ordinary queries outside a
matching claim. These show relevant checks without writing Compound
receipts, spending the author's budget or offering worktree reporting.
The CLI only refreshes a matching local pointer. A branch name alone
cannot bind a checkout. Explicit `--bind` remains available for recovery.

A bound author, a successful worktree claim and the unattended dispatcher
send `read_intent=author&binding=<fingerprint>` on the same GET. The
fingerprint covers project, task, claim epoch, owner thread and generation
using the claim token as an HMAC key. Never send the token in the URL.
Core verifies the current claim and returns `author_read.matched` outside
the prompt. A mismatch becomes a preview. Older pointers without a
generation also have to match the token, epoch and thread, then refresh
their generation on this read. The fingerprint grants no permissions
and never acknowledges a revision or approves delivery.

Older clients can continue using `?view=author` without either parameter.
Such requests retain historical author-presentation behavior. Older
servers ignore the new parameters, so they can still record previews
as presentations. Upgrade Core first for attribution isolation. New clients
compact older responses in one read, with conflict hints limited to the
exclusive leases reported by that server. Use `dcp task context --id <TASK_ID> --full`
or `?full=true` for the original fields and diagnostic details. A worktree
claim returns binding metadata in `task` and the author packet in `context`.
The raw HTTP claim retains the original task record.

## Advisory worktree snapshots

Use the optional `path_observation` envelope on a live claim, lean author
context, heartbeat or `spec-rev?path_observation=1` to negotiate version 1. The offer supplies
the current owner generation, observation revision and target branch.
Projects without an offer do not need an observation call. The guide exposes
`path_capabilities`. Automatic delivery and observation are independent.

The path observation POST requires `claim_token`, `expected_owner_gen` and
`expected_revision`. Send `complete=true`, `paths` and optional `added_paths`
for a complete replacement. A complete empty list withdraws a report.
A report is limited to 256 repository files and 32 KiB of normalized data.
Stale, partial and oversized reports cannot replace the previous snapshot.
The response includes `revision`, `accepted`, `changed` and `conflicts`.
A warning about concurrent editing can accompany an accepted observation.
Protected changes and exclusive collisions keep the previous snapshot.

Only for an active author response, send `present=true` to include new
`compound_lessons` and `compound_mount` within that claim's remaining budget.
The same option without a path list requests presentation of the exact
recorded revision. Passive reports, including heartbeat coordination, never
present suggestions. A report cannot establish verification, modify the task
plan, release a lease or authorize delivery.

## Project settings and system runtime

| Method and route | Required scope | Request or result |
| --- | --- | --- |
| GET /ui/projects/{pid}?view=settings | tasks:read or projects:read | Project Settings page with effective values and their sources |
| GET or HEAD /ui/system | global projects:read | System Runtime page or its headers |
| GET /v1/system/overview | global projects:read | Service, security, storage and capacity summaries |
| GET /v1/projects/{pid}/settings | tasks:read or projects:read | Public effective settings grouped by section |
| POST /v1/projects/{pid}/settings/explain | tasks:read or projects:read | Preview verification, review, signoff and protected paths for `changed_files` and optional `labels` |
| POST /v1/projects/{pid}/settings/patch-preview | tasks:read or projects:write | Validate allowlisted `changes` and return TOML, a diff and `expected_updated_at` |
| PATCH /v1/projects/{pid} | projects:write | Apply previewed `changes` with `expected_updated_at` for a directly managed project |
| POST /v1/projects/{pid}/pause or /v1/projects/{pid}/resume | projects:write | Change project state. Settings clients send `{"settings_action":true}` |
| POST /v1/operator-notifications/test | projects:write on the supplied project | Send `project_id` and `settings_action: true`. Add `dry_run: true` for a preview, or inspect the queue receipt |

## Agent messages and endpoints

| Method and route | Required scope | Request or result |
| --- | --- | --- |
| GET /v1/projects/{pid}/harnesses | tasks:read, tasks:write or notify:relay | Declared harness names and public addressing metadata |
| GET /v1/coordination/endpoints | tasks:read, tasks:write or notify:relay | Live endpoints in authorized projects, optionally filtered by `project_id` and `host_id` |
| POST /v1/coordination/endpoints/register | tasks:write or notify:relay | Register or renew a project, harness and session on a host with a TTL |
| POST /v1/projects/{pid}/messages/consume-claim | tasks:read and tasks:write | Claim a matching headless request by harness, kinds and optional host, model and maximum reply depth |
| POST /v1/projects/{pid}/messages/{mid}/reconcile | tasks:write | Record `outcome` and required `detail` for an uncertain wake. Outcomes are `delivered`, `failed` and `retry` |
| GET /ui/api/projects/{pid}/tasks/{tid}/detail | tasks:read | Display fields, task detail HTML and up to eight inbound or outbound `a2a_messages`, newest first |
| POST /ui/api/projects/{pid}/messages/{mid}/reconcile | tasks:write | Record a checked outcome of `delivered` or `failed`. Optional text fields are `note`, `error`, `external_ref` and `detail` (each up to 512 characters) |

Browser mutations use the UI's origin, JSON content type and trusted-proxy or Bearer authorization checks. Browser task responses omit the worker's `claim_token` and internal `context`. Timeline and settlement responses expose addressing metadata, mailbox and wake status, and short public summaries. Raw message bodies, relay diagnostics, evidence references and lease tokens stay out of those responses. Mailbox acknowledgment and wake delivery are independent. An enqueued wake, a hook-only wake and an unconfirmed session start each have their own display status. The two settlement actions are available only for an uncertain wake. Concurrent settlements of the same wake return a conflict once one succeeds.
