# Configuration

## Project manifest

Register a TOML or JSON manifest. Start from the [generic multi-lane template](../../examples/generic-project.toml) or a complete policy with a custom reviewer in the [advanced example](../../examples/advanced-policy/project.toml). Keep credentials outside the manifest. Top-level TOML scalar settings must precede the first table header.

| Section or field | Meaning |
| --- | --- |
| `[project]` | Required `id`. Defaults include provider `local`, branch `main` and adapter `generic.v1`. For GitHub set `provider`, `host`, `repository_id` and `repo` (owner/name). |
| `task_authority`, `delivery_mode` | Select the task authority and the Git delivery target. See [GitHub](../guides/github.md) for independent mirror and backup settings. |
| `[[task_display_prefixes]]` | Map a category `label` to an ID `prefix`. Agents discover configured labels through the live guide. |
| `[tasks]`, `protected_paths` | Path planning, claim reservations and automatic expansion. Declare protected repository paths as a top-level list. |
| `[verify]` | Pick `executor`, canonical `repo_path`, optional cache key, image and runtime profile. Use `strategy = "commands"` or `"python_monorepo"`. Under `python_monorepo`, set optional `targeted_fast_shard_threshold` (integer, default `0` = off) and `max_targeted_fast_shards` (positive integer, default `3`) to split heavy targeted `fast` runs into parallel shards with independent lane-cache inputs. |
| `[[verify.commands]]` | Give each command a unique name and argv array in `cmd`. Optional controls include `cwd`, `paths`, stage, timeout, per-lane image and services. For `local_sandbox`, set `env.TMPDIR` to an existing absolute directory to choose a scratch volume. Each command receives a fresh private child that is removed on exit. By default scratch stays inside the disposable job workspace. [Docker and PostgreSQL](../../examples/docker-postgres/project.toml) |
| `[merge]` | Target branch, merge strategy, auto-merge and local-only delivery. Migration prefixes select Alembic validation and locks. Other serialized prefixes can protect shared infrastructure. |
| `[review]` | Select merge review mode. Nested `[review.pre_land]`, `[review.post_land]` and `[review.signoff]` own candidate routing, independent settlement and human signoff. [Acceptance](../concepts/acceptance.md) |
| `[goal_catalog]` | Set `repo_relpath` for the protected, Git-versioned catalog. Awards require separate evidence. |
| `[wake]`, `[harnesses.<name>]` | Configure a wake inbox and project-level harness metadata (model, family, session variable). Commands and API endpoints belong in machine-local settings. |
| `[resources.<key>]` | Declare a shared resource with advisory or fenced access. |
| `[operator_notify]` | Enable the `pull_relay` transport. Select events, cooldown and daily budget. A relay claims notifications, delivers them externally and settles the result. |
| `[patrol]`, `[compound]` | Enable current-board diagnosis or configure historical evidence collection, reviewer injection and distillation budgets. |
| `[git_backup]` | Opt in to fast-forward remote backup with `remote_url`, `token_env`, `push_on_land` and interval/retry settings. |

Run `dcp project lint project.toml` before registration. Inspect the effective policy for a specific diff with `dcp project explain --files src/example.py --json`.

## PostgreSQL integration tests

When a pytest collection hook creates a database unless each module explicitly opts out,
set the same module flag in the verification policy.

```toml
[verify]
strategy = "python_monorepo"
split_non_pg_integration = true
pg_requirement_flag = "NEEDS_DB"
```

For targeted integration tests, the selector checks the candidate Git tree before starting
workers. Only a module with a single top-level `NEEDS_DB = False` (optionally annotated)
that also passes the existing PostgreSQL dependency checks may enter `integration-nopg`.
Missing, conditional, computed or conflicting declarations keep the file in the database
lane. For each file otherwise eligible, the plan reports
`integration_pg_required:NEEDS_DB:<path>`. Inspect the fixture and collection hook before
changing a declaration. Leaving out `pg_requirement_flag` preserves dependency-only
selection. Full runs retain their existing database setup.

## Task path coordination

The registered project selects a `[tasks]` policy. A task may omit paths at creation.
A literal `.` in the plan declares the whole repository. With the default
reservation policy, claiming that plan normally excludes other writers.

| `path_mode` | Task-linked delivery |
| --- | --- |
| `legacy` (default) | Keep existing plans and configured new-file exceptions. Unscoped legacy tasks still check active leases and protected prefixes. |
| `strict` | Require each changed file to be covered by an explicit file or directory declaration. An empty plan permits exploration only. |
| `read_only` | Reject delivery writes, even with a whole-repository declaration. |
| `adaptive` | Accept optional worktree reports. A Core advertising `automatic_delivery` can extend ordinary changes at delivery after checking the trusted Git diff, live ownership and project rules. |

For example, a project can restrict automatic expansion to specific directories.

```toml
protected_paths = ["src/release"]
[tasks]
path_mode = "adaptive"
parallel_paths = true
adaptive_paths = ["src", "tests"]
shared_non_exclusive_paths = ["docs"]
exclusive_path_prefixes = ["src/generated"]
```

Set `parallel_paths = true` to separate the task plan from claim reservations.
This option requires `path_mode = "adaptive"` and defaults to false. On a new
parallel claim, overlapping plans can run together. No planned path creates a
reservation. Check `dcp guide --json` for the registered policy and the
current task receipt for actual reservations.

Optional `tasks.global_conventions` accepts up to 16 concise strings (each <= 320
characters) declaring project-wide cross-layer invariants or runtime rules. DCP
injects them into `dcp guide` and `dcp task context --id <TASK_ID>` (`global_conventions`) so
every worker sees global rules without relying on fragmented per-task file lists.

Use literal repository-relative paths. An omitted `adaptive_paths` permits ordinary files throughout the repository. An empty list disables expansion. Protected prefixes, migration and serialized paths, the goal catalog, root dotfiles and dot-directories, CI entrypoints, shared test configuration and package initializers require an explicit declaration. Explicit declarations still respect review, verification, serialization and governance rules. Under adaptive coordination `allow_new_test_files = false` disables implicit additions under the test prefixes and `allow_new_sibling_splits = false` disables other implicit additions. Verify the service capability before relying on automatic expansion.

Reports contain up to 256 files and 32 KiB per snapshot. They carry paths only, with added files marked separately. Identical reports keep their revision. Overlapping observations warn both authors when they next report. A conflicting exclusive reservation or an unauthorized file rejects the entire update. A complete empty report withdraws the author's suggestions. Missing or partial reports leave existing records intact.

Observations belong to one claim generation. A release, scope edit or relevant project policy change invalidates the snapshot for refresh. Expired and replaced claims cannot supply evidence. Switching to a stricter mode leaves the task plan and explicit locks intact. The next delivery evaluates the current policy, regardless of the earlier report.

### Exceptions for exclusive claims

Use `tasks.exclusive_path_prefixes` only for work that genuinely requires
competing writes to wait. The setting requires both `path_mode = "adaptive"`
and `parallel_paths = true`. Omitting it or setting it to `[]` denies new
exclusive requests. An entry permits a request for that literal
repository-relative path or its descendants. It never acquires a lease by
itself. The example permits `src/generated` and `src/generated/index.py`,
but excludes `src` and `src/generated-old`. Wildcards and the repository
root are invalid.

For an approved exception, the [CLI](cli.md#exclusive-claim-exceptions)
accepts `--exclusive-paths` at claim time. The server checks each requested
path against the current list and active reservations. A confirmed lease
blocks overlapping lease requests and competing deliveries even under a
shared prefix. It grants no additional write permission. Narrowing or
removing the list leaves existing leases in place until release. Remove
the setting before disabling parallel plans.

### Delivery and path conflicts

An adaptive task may land directly without an observation or editor hook. The server reads the committed changes and checks the live policy and all active reservations. A conflicting exclusive reservation can put the operation back in the queue before review or publication. The operation reports `path_wait` and its next eligible time. Use the original operation ID to check progress. Release wakes eligible waiters. Retries check task ownership, the exact revision, the actual diff and the latest target again. A wait ends after 12 retries or 10 minutes. Cancellation and a replacement candidate invalidate the original wait.

A clean merge can redirect an edit through an upstream rename. The server requests an updated candidate if the projected result introduces new targets outside the reviewed change. A content conflict returns `merge_conflict`. Keep the same worktree, reconcile both changes against the reported base and submit the new commit. An uncertain external publication must be reconciled before any retry.

Use `/land` for all task-linked changes. Strict and adaptive projects require the current claim token. The bound CLI provides it automatically. A task ID alone cannot stand in for an active claim. The worker checks the original task revision again before publishing, even if a newer revision was acknowledged while checks were running. Resubmit against the updated contract if the revision changes.

A delivery without a task has no explicit grants. Under adaptive coordination, it can touch only ordinary files that satisfy the configured expansion and addition rules. A verified catalog-only governance change uses its own approval. The server rechecks these conditions against the actual result before publication.

The lower-level `/deliver` endpoint rejects task identity and claim fields. Operations without a task must also respect active reservations. A strict project requires a task or explicitly authorized catalog governance. A project can return to its previous mode without rewriting stored plans. Previously waiting operations lose automatic expansion when it is disabled.

## Client profile and checkout

`.dcp.toml` identifies the registered project in a checkout. A separate client profile selects Core. For example, save the following as `~/.config/dcp/client.toml` and supply the token via the named environment variable.

```toml
core_url = "https://control.example.org"
token_env = "DCP_API_TOKEN"
```

Use `--config` for another profile or `--db` for a local database. [Connection modes](cli.md)

### Worktree location and hydration

Add an optional `[worktree]` table to the **primary checkout's** `.dcp.toml`. Both [worktree creation commands](cli.md#creating-worktrees) read this table. Keep local inputs and any in-repository worktree parent in Git's ignore rules.

```toml
[worktree]
root_dir = ".worktrees"
copy_paths = [".env.local", "fixtures/local"]
cow_clone_paths = ["node_modules"]
python_venv = ".venv"
cow_fallback = "skip"
shared_readonly_paths = ["datasets/reference"]
```

The CLI chooses the parent in this order:

1. `--worktree-dir` (relative to the current directory if given a relative path).
2. The project's `worktree.root_dir` in the local mirror registry.
3. `[worktree].root_dir` in the primary checkout.
4. `dcp-worktrees` under the system temporary directory.

A configured parent can be an absolute local path or a relative path inside the primary checkout. To override individual settings on one machine, add a `"worktree"` object to the existing project entry under `projects` in `local_mirrors.json`. For example, `"worktree": {"root_dir": ".local-trees", "copy_paths": []}` replaces the parent and clears the copy list while retaining other project settings. Select a different registry with `--mirrors-file`.

Each list defaults to empty. Paths are literal and relative to the primary checkout. DCP processes them in the following order.

- `copy_paths` creates independent copies of files and directories.
- `cow_clone_paths` requests copy-on-write clones using `cp -cR` on macOS after a same-volume clone check, or `cp -a --reflink=always` on Linux. If cloning fails, `"skip"` records a warning in `hydration.skipped`. Set `cow_fallback = "copy"` to allow a full independent copy. DCP never substitutes a link to a writable dependency directory.
- `shared_readonly_paths` creates links only to existing files or trees that are already read-only throughout and contain no symlinks. DCP checks permissions at creation and leaves the source unchanged. Keep these sources read-only for the lifetime of the worktree.

DCP skips missing sources, existing destinations, paths tracked in either checkout, directories containing tracked files, and unsafe entries. Absolute hydration paths, parent traversal, `.git` components and symlinks along a declared path are forbidden. A copied or cloned tree may contain relative symlinks only if they stay within that tree. An external interpreter link in a virtual environment, for example, causes generic `cow_clone_paths` to skip that environment.

Use `python_venv = ".venv"` instead to hydrate a PEP 405 Python virtual environment. DCP verifies `pyvenv.cfg`, allows external symlinks only for `bin/python*` (or `Scripts/python*`) binaries owned by `pyvenv.cfg`'s `home` directory, clones via strict copy-on-write (respecting `cow_fallback`), and atomically relocates `bin/*` shebangs, activate scripts, editable `.pth`/`.egg-link`/`__editable__*.py` entries and editable `direct_url.json` URLs to the new worktree without mutating the primary checkout. The hydration receipt reports relocated counts and `lockfiles_changed` whenever dependency manifests differ between the primary checkout and the new worktree.

### Machine-local worktree hooks and ports

Configure commands in `~/.config/dcp/worktrees.toml` under the registered project ID. Set `DCP_WORKTREES_FILE` to an absolute path to select another file. Keep it outside Git checkouts, owned by the current user and writable only by that user. DCP ignores hook commands in checkout anchors and mirror registries.

```toml
[projects.demo]
setup = ["/opt/tools/worktree-services", "start"]
teardown = ["/opt/tools/worktree-services", "stop"]
timeout_seconds = 60
port_base = 10000
port_stride = 100
port_slots = 100
```

Replace `demo` and the example programs with your project ID and trusted local tools. Both commands are optional. Use a non-empty array of non-empty strings with an absolute executable or a program on the machine's PATH. DCP ignores relative PATH entries, rejects executables inside the mirror or linked checkout and passes arguments directly without shell expansion. Each command runs in the linked checkout with the operator's privileges. Avoid tools that automatically load untrusted scripts from that directory. The timeout applies separately to each command.

The numeric settings above show the defaults. DCP assigns the lowest available integer slot starting at zero. It reserves a block of `port_stride` ports starting at `port_base + slot * port_stride`. Blocks must fit in ports 1 through 65535. If omitted, the slot count is capped at the number of complete blocks that fit. DCP avoids both duplicate slots and overlapping blocks across projects sharing the same guard state. It does not bind sockets or check other applications.

The allocator uses a file lock and stores reservations in `worktree-ports.json` under `$DCP_STATE_DIR/workspace-guard` (by default `~/.local/state/dcp/workspace-guard`). Use the same state directory across invocations. Teardown keeps the original port assignment even if the settings change. Successful removal releases the slot. Allocation and applied garbage collection also reclaim entries for missing directories.

Both hooks receive the following variables. The JSON receipt repeats these six values as strings in `env`.

| Variable | Value |
| --- | --- |
| `DCP_WORKTREE_PATH` | Absolute checkout path |
| `DCP_WORKTREE_NAME` | Checkout directory name |
| `DCP_BRANCH` | Short Git branch name or `detached` |
| `DCP_TASK_ID` | Original task ID or create argument, empty for a previously unregistered worktree |
| `DCP_PORT_SLOT` | Reserved slot number |
| `DCP_PORT_BASE` | First port of the reserved block |

## Server and proxy

Server options include `--host`, `--port`, `--workers`, `--auth-config`, `--trusted-proxy-config` and rotating log options. Proxy access is **server-local**. The proxy file uses flat fields, without a `[proxy_access]` wrapper. Project policy cannot grant a proxy identity access. [Proxy configuration and launch examples](../operations/self-hosting.md)

## Project Settings permissions

1. **Inspect effective policy.** Open the project's Settings page to see configured values, their sources and observation times. Enter changed paths and labels to preview verification commands, protected paths, review and signoff.
2. **Operate and preview changes.** Operators can pause or resume a project and preview or enqueue a test notification. Prepare a TOML diff for editable fields such as task ID prefixes and Patrol settings. For repository-managed manifests, apply the diff through the repository workflow. Directly managed projects also accept an authorized update against the preview's version.
3. **Inspect protected controls.** Execution commands, repository locations and credential configuration are read-only on this page. Integration summaries indicate whether credentials are configured. Manage the actual credentials on the host.

## Machine-local ACP harnesses

Configure an Agent Client Protocol (ACP) command in `~/.config/dcp/harnesses.toml` or the file selected by `DCP_HARNESSES_FILE`. Project manifests can supply harness metadata only.

```toml
[harnesses.local_agent]
acp_cmd = ["my-agent", "acp"]
timeout_sec = 180
env_allowlist = ["MY_AGENT_API_KEY"]
acp_wake_enabled = true
```

- `acp_cmd` supplies both headless modes. Use an argv list or a quoted command string such as `"my-agent acp"`. DCP splits the string with `shlex` and runs the resulting argv without a shell. The executable must be literal. Other arguments can use `{model}`, `{effort}`, `{workdir}`, `{mode}` and `{timeout_sec}`. Prompts travel over stdin.
- Keep `binary`, `readonly_cmd`, `write_cmd`, `dev_cmd`, `full_cmd` and HTTP settings (`http_llm`, `wire_format`, `api_base`, `api_key_env`) out of this table. ACP replaces preset commands and their credential allowlists. DCP passes basic runtime variables and explicitly allowed keys, stripping DCP and GitHub tokens even if listed.
- `acp_wake_enabled = true` is shorthand for `wake_driver = "acp"`. Both require `acp_cmd`. ACP wake is opt-in and conflicts with `hook_only`, `wake_cmd` and other wake drivers. The agent must support `session/load`.
- ACP harnesses enforce the same machine-local `max_permission` ceiling (`readonly`, `workspace_dev` default, or opt-in `workspace_full`) before launch, evaluate every `session/request_permission` callback against `workdir` / `allowed_paths` and destructive-command guardrails, and return a sanitized `permission_decisions` audit list (`tool_kind`, `decision`, `reason_code`). Native ACP CLIs such as `agy acp` can be configured directly via `acp_cmd = ["agy", "acp"]`. Reviews and wakes always run strictly at `readonly`. See [ACP setup and isolation](../extending/harnesses.md#connect-an-acp-agent-over-stdio).

## Machine-local harness permissions

Configure each harness in `~/.config/dcp/harnesses.toml` or the file selected by `DCP_HARNESSES_FILE`. Project manifests cannot set command templates or raise the ceiling.

```toml
[harnesses.codex]
max_permission = "readonly"
priority = 20
models = ["gpt-6*", "gpt-5*"]

[harnesses.local_agent]
max_permission = "workspace_dev"
readonly_cmd = ["local-agent", "review", "{prompt}"]
dev_cmd = ["local-agent", "edit", "--directory", "{workdir}", "{prompt}"]

[agents.fast-helper]
harness = "codex"
model = "gpt-6.2-astra"
effort = "medium"
aliases = ["helper"]
```

The levels in ascending order are `readonly`, `workspace_dev` and `workspace_full`. For `harness run` and `coord dispatch`, each harness defaults to a **ceiling** of `workspace_dev`, and enabling full access requires setting `max_permission = "workspace_full"` and explicitly requesting that level. For `agent call`, `--permission inherit` passes through the calling session's permission tier unless an explicit `max_permission` ceiling is configured in `harnesses.toml`. Optional `models` glob lists, `priority` integers (lower wins) and `[agents.<name>]` tables control automatic model-to-harness routing and aliases for `agent call`. Review the [native permission mappings](../extending/harnesses.md#choose-headless-permissions) before enabling full access.

For a custom CLI, set `readonly_cmd`, `dev_cmd` and optionally `full_cmd` for the levels it supports. The legacy `write_cmd` still works in place of `dev_cmd`. Supplying both is an error. Defining `full_cmd` alone never raises the ceiling. HTTP harnesses support read-only requests and reject CLI command templates.

DCP expands placeholders in individual arguments and launches the executable directly. The first argument must be a fixed executable. Omit `{prompt}` to receive the prompt on stdin. A custom command must enforce the permissions it advertises. The subprocess environment excludes `DCP_TOKEN`, `GITHUB_TOKEN`, `GH_TOKEN` and copies of their values, even when the variable names appear in `env_allowlist`.

## Host routing and schedules

Each `[harnesses.<name>]` declaration can supply a model, family, aliases, session environment variable and hook format. Register the live endpoint with its `host_id`, harness and session ID through the coordination API. An explicit target host takes precedence over that registration. Configure `DCP_HOST_ID` or pass the same `--host-id` to the relay or consumer on that machine. [Harness setup](../extending/harnesses.md)

Scheduled verification without an explicit branch resolves the registered project's `default_branch`, including branches such as `trunk`. Supply both `--window-start` and `--window-end`, or omit both. The interval includes its starting hour and excludes its ending hour in the configured UTC offset. A start later than the end spans midnight. [Schedule commands](cli.md#verification-schedules-and-snapshots)
