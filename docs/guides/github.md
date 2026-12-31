# Connect GitHub

Choose each integration according to who owns the task, the tests and the target branch.

| Integration | Behavior |
| --- | --- |
| Issues mirror | With DCP task authority, create or update a task with `--sync-github` to request a mirror write. Import with `dcp task sync-github`. The default `auto_close_on_complete = false` keeps the linked issue open after local completion. |
| Actions observation | The `github_actions` executor reads GitHub checks for the exact commit. Configure the workflow in GitHub to produce those checks. |
| Pull request delivery | For a GitHub provider the normal delivery mode is `github_pr`. Stage the candidate on the PR, then submit its number and exact commit. DCP checks readiness and merge policy against that head. |
| Git backup | Under `local_main`, a successful local delivery can enqueue an asynchronous fast-forward push. Divergence prevents a non-force backup and needs operator reconciliation. |

## Credentials and token scopes

Core resolves GitHub credentials from the host environment in order: `GITHUB_TOKEN`, then `GH_TOKEN`, then falling back to an authenticated `gh` CLI when available. Keep tokens out of `project.toml` (reference only the environment variable name such as `token_env = "GITHUB_TOKEN"` under `[git_backup]`).

Required permissions for a Fine-grained Personal Access Token (or equivalent Classic PAT `repo` scope):

- **Issues: Read & write** — required for issue mirroring (`--sync-github` / `dcp task sync-github`).
- **Pull requests: Read & write** — required for `github_pr` delivery and PR merge readiness checks.
- **Contents: Read & write** — required for `github_pr` merges and `[git_backup]` fast-forward pushes.
- **Commit statuses & Actions / Checks: Read** — required for `github_actions` verification observation.

## Webhooks (optional)

To receive real-time GitHub issue, PR and check events without waiting for polling, point a GitHub repository webhook to:

```text
POST https://<your-dcp-host>/v1/projects/<PROJECT_ID>/webhooks/github
```

Configure the same shared secret on GitHub and on `dcp serve` using either of two mechanisms:

- **Config file (CLI flag)**: pass `--webhook-secrets-config <PATH>` to `dcp serve`, pointing to a JSON or TOML file mapping `<project_id> -> <secret>` (either top-level `{"my-project": "<shared-secret>"}` or nested `{"projects": {"my-project": "<shared-secret>"}}`).
- **Environment variable**: set `DCP_WEBHOOK_SECRETS_JSON` to a JSON object mapping `<project_id> -> <secret>`, for example `DCP_WEBHOOK_SECRETS_JSON='{"my-project":"<shared-secret>"}'`.

When both are configured, `--webhook-secrets-config` overrides `DCP_WEBHOOK_SECRETS_JSON` for matching project IDs. Once configured, DCP verifies the `X-Hub-Signature-256` (HMAC-SHA256) signature on `POST /v1/projects/<PROJECT_ID>/webhooks/github` before enqueueing any event, and rejects requests for projects without a configured secret.

## Delivery and backup commands

`delivery_mode` selects the target. A local provider or `merge.local_only = true` requires `local_main`. A GitHub project can also explicitly select local-main delivery. Git backup has its own opt-in `[git_backup]` section with the remote URL and credential variable name.

Run the PR delivery command from the matching bound worktree.

```sh
dcp pr --aggregate pr:<PR_NUMBER> --commit <SHA>
dcp land --wait --pr <PR_NUMBER> --commit <SHA> --task <TASK_ID> --author-model <MODEL>
dcp project backup --project <PROJECT_ID> --status
```

For backups of the board database and verification evidence, use the [state backup procedure](../operations/backup-and-restore.md).
