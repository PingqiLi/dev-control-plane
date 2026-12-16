# Onboard a Git repository

Prerequisites: **Git 2.38+** (for `git merge-tree --write-tree`) and **Python 3.12+**.

## Level 1 · Register the current checkout

Check out the branch you want to deliver to, with at least one commit. In that checkout run:

```sh
dcp up
dcp init
dcp doctor
dcp status
```

`dcp init` creates or reuses a local canonical bare repository (`~/.local/state/dcp/canonical/<PROJECT_ID>.git`), registers the project, adds the `dcp-local` remote and anchors the checkout with `.dcp.toml`. Inspect the receipt for `project_id`, `default_branch`, the repository path and selected verification commands. When auto-detection finds no test runner it falls back to a Git connectivity check; supply a real test explicitly when needed, for example `dcp init --verify-cmd "python3 -m unittest discover -v"`.

### Complete your first delivery loop

1. Create and claim a task in an isolated worktree:
   ```sh
   dcp guide
   dcp task add --title "Document how to run tests" --paths README.md --ac "README includes the test command"
   dcp task claim --id T-1 --harness human --worktree
   ```
2. Change into the returned `worktree_path` and run `dcp task context --id T-1`. Check the `paths` plan against the current project guide. If parallel plans are enabled, another task can edit the same file in its own worktree. Edit `README.md`, commit your change and land it:
   ```sh
   dcp land --wait
   ```
3. Return to your primary checkout to fast-forward it from the canonical `dcp-local` remote (using `default_branch` and `project_id` from the `dcp init` receipt) and prune eligible worktrees:
   ```sh
   git pull --ff-only dcp-local <DEFAULT_BRANCH>
   dcp worktree gc --project <PROJECT_ID> --apply
   ```
   Successful `dcp land` records the exact landed commit SHA in the worktree's Git admin directory (`dcp-landed.json`), so `dcp worktree gc` automatically recognizes clean squash-merged worktrees after a short grace window (default 10 minutes, configurable via `DCP_WORKTREE_LANDED_GRACE_SECONDS`) without relying on old commit-ancestry checks; new commits or uncommitted edits revoke eligibility.

To connect Codex, Claude Code, Antigravity, Cursor, Gemini CLI or custom coding agents to this repository, follow [Connect coding agents](agent-setup.md) and the [worker workflow](../guides/worker-workflow.md).

## Level 2 · Version project policy

Keep one complete `project.toml` as the source for registered policy. Start from the [local example](../../examples/local-demo/project.toml) or [generic multi-lane template](../../examples/generic-project.toml). Preserve the project identity and the actual `verify.repo_path` from registration. The checkout anchor (`.dcp.toml`) locates the project; tests, review, merge and label policy belong in the manifest.

```toml
[[task_display_prefixes]]
label = "Documentation"
prefix = "DOC"
```

Lint offline, compare against the registered policy, apply the reviewed manifest, then inspect what would run for a real changed path:

```sh
dcp project lint project.toml
dcp project diff project.toml
dcp project update project.toml
dcp project explain --files README.md --text
dcp guide
```

For a new project already backed by a canonical repository, use `dcp project register project.toml` and then `dcp project init --project <PROJECT_ID>` in its checkout. [Configuration reference](../reference/configuration.md)

## Troubleshooting & FAQ

| Symptom | Cause & Fix |
| --- | --- |
| **`dcp doctor` fails `git_merge_tree_write_tree`** | Atomic worktree-free landing requires **Git 2.38+**. Upgrade Git (e.g. `brew install git` on macOS or the Git PPA on Ubuntu 22.04). |
| **How do I stop the background Core started by `dcp up`?** | `dcp up` prints the server PID and logs to `~/.local/state/dcp/up.log`. Send `kill <PID>` (SIGTERM) for a graceful shutdown. |
| **Port 8780 is already in use (or bound to another database)** | Start on a different loopback port with `dcp up --port 8781` (or point to the matching `--db <DB_PATH>`). |
| **`dcp up` / `dcp init` exits with code 2 when a remote `client.toml` exists** | Local-database commands refuse to run against a remote target. If `~/.config/dcp/client.toml` exists, `unset DCP_CONFIG` alone is not enough because the CLI still reads the default client profile. Pass the global `--db <PATH>` option **before** the subcommand to force direct local SQLite access, for example `dcp --db ~/.local/state/dcp/state.sqlite3 up`, `dcp --db ~/.local/state/dcp/state.sqlite3 init`, `dcp --db <DB_PATH> backup snapshots/today`, or `dcp --db <DB_PATH> recover expire-leases`. |
| **`dcp task claim --id T-1 --harness human` asks for `--owner`** | `human` auto-falls back to your OS user / `git user.name` only when `--worktree` is passed. Either add `--worktree` or pass `--owner alice`. |
| **Primary checkout does not show newly landed commits** | Local `dcp init` delivers to the canonical bare repository (`dcp-local`). Run `git pull --ff-only dcp-local <DEFAULT_BRANCH>` (using `default_branch` from the `dcp init` receipt) in your primary checkout (or configure `dcp mirror sync`). |
| **Docker verification fails or produces root-owned artifacts** | Confirm `docker info` succeeds and required images are pulled; pass `--verify-container-user <UID:GID>` when starting `dcp serve` (a server startup option, not a `[verify]` key in `project.toml`) if your host needs UID:GID mapping. See [Docker & PostgreSQL example](../../examples/docker-postgres/README.md). |
