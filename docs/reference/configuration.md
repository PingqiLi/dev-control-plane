# Configuration

## Project manifest

Register a TOML or JSON manifest. Start from the [generic multi-lane template](../../examples/generic-project.toml) or a complete policy with a custom reviewer in the [advanced example](../../examples/advanced-policy/project.toml). Keep credentials outside the manifest. Top-level TOML scalar settings must precede the first table header.

| Section or field | Meaning |
| --- | --- |
| `[project]` | Required `id`. Defaults include provider `local`, branch `main` and adapter `generic.v1`. For GitHub set `provider`, `host`, `repository_id` and `repo` (owner/name). |
| `task_authority`, `delivery_mode` | Select the task authority and the Git delivery target. See [GitHub](../guides/github.md) for independent mirror and backup settings. |
| `[[task_display_prefixes]]` | Map a category `label` to an ID `prefix`. Agents discover configured labels through the live guide. |
| `[tasks]`, `protected_paths` | Shared non-exclusive paths and controlled new-file allowances. Declare protected repository paths as a top-level list. |
| `[verify]` | Pick `executor`, canonical `repo_path`, optional cache key, image and runtime profile. Use `strategy = "commands"` or `"python_monorepo"`. |
| `[[verify.commands]]` | Give each command a unique name and argv array in `cmd`. Optional controls include `cwd`, `paths`, stage, timeout, per-lane image and services. [Docker and PostgreSQL](../../examples/docker-postgres/project.toml) |
| `[merge]` | Target branch, merge strategy, auto-merge and local-only delivery. Migration prefixes select Alembic validation and locks. Other serialized prefixes can protect shared infrastructure. |
| `[review]` | Select merge review mode. Nested `[review.pre_land]`, `[review.post_land]` and `[review.signoff]` own candidate routing, independent settlement and human signoff. [Acceptance](../concepts/acceptance.md) |
| `[goal_catalog]` | Set `repo_relpath` for the protected, Git-versioned catalog. Awards require separate evidence. |
| `[wake]`, `[harnesses.<name>]` | Configure a wake inbox and project-level harness metadata (model, family, session variable). Commands and API endpoints belong in machine-local settings. |
| `[resources.<key>]` | Declare a shared resource with advisory or fenced access. |
| `[operator_notify]` | Enable the `pull_relay` transport. Select events, cooldown and daily budget. A relay claims notifications, delivers them externally and settles the result. |
| `[patrol]`, `[compound]` | Enable current-board diagnosis or configure historical evidence collection, reviewer injection and distillation budgets. |
| `[git_backup]` | Opt in to fast-forward remote backup with `remote_url`, `token_env`, `push_on_land` and interval/retry settings. |

Run `dcp project lint project.toml` before registration. Inspect the effective policy for a specific diff with `dcp project explain --files src/example.py --json`.

## Client profile and checkout

`.dcp.toml` identifies the registered project in a checkout. A separate client profile selects Core. For example, save the following as `~/.config/dcp/client.toml` and supply the token via the named environment variable.

```toml
core_url = "https://control.example.org"
token_env = "DCP_API_TOKEN"
```

Use `--config` for another profile or `--db` for a local database. [Connection modes](cli.md)

## Server and proxy

Server options include `--host`, `--port`, `--workers`, `--auth-config`, `--trusted-proxy-config` and rotating log options. Proxy access is **server-local**. The proxy file uses flat fields, without a `[proxy_access]` wrapper. Project policy cannot grant a proxy identity access. [Proxy configuration and launch examples](../operations/self-hosting.md)

## Project Settings permissions

1. **Inspect effective policy.** Open the project's Settings page to see configured values, their sources and observation times. Enter changed paths and labels to preview verification commands, protected paths, review and signoff.
2. **Operate and preview changes.** Operators can pause or resume a project and preview or enqueue a test notification. Prepare a TOML diff for editable fields such as task ID prefixes and Patrol settings. For repository-managed manifests, apply the diff through the repository workflow. Directly managed projects also accept an authorized update against the preview's version.
3. **Inspect protected controls.** Execution commands, repository locations and credential configuration are read-only on this page. Integration summaries indicate whether credentials are configured. Manage the actual credentials on the host.

## Host routing and schedules

Each `[harnesses.<name>]` declaration can supply a model, family, aliases, session environment variable and hook format. Register the live endpoint with its `host_id`, harness and session ID through the coordination API. An explicit target host takes precedence over that registration. Configure `DCP_HOST_ID` or pass the same `--host-id` to the relay or consumer on that machine. [Harness setup](../extending/harnesses.md)

Scheduled verification without an explicit branch resolves the registered project's `default_branch`, including branches such as `trunk`. Supply both `--window-start` and `--window-end`, or omit both. The interval includes its starting hour and excludes its ending hour in the configured UTC offset. A start later than the end spans midnight. [Schedule commands](cli.md#verification-schedules-and-snapshots)
