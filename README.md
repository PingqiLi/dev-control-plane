# Dev Control Plane

DCP is a self-hosted, local-first development control plane with **zero third-party runtime dependencies**. Humans and coding agents claim tasks from one board, work in separate checkouts, verify a candidate commit in isolation and land it atomically with an exact-head compare-and-swap. A dependent task becomes ready automatically when its prerequisites finish.

[English documentation](docs/index.md) · [Agent setup template](docs/getting-started/agent-setup.md) · [中文入门与文档导航](docs/zh/index.md) · [Release notes](CHANGELOG.md)

| Tool | Where it fits in a delivery |
| --- | --- |
| DCP | Owns the task graph, path leases, verification receipts and the decision to advance the target branch. |
| GitHub Issues / Actions | Track public work and run CI. DCP can mirror issues, observe checks and deliver through a PR. |
| Linear | Plan and prioritize product work. Teams can turn a selected outcome into a DCP task with planned paths and acceptance criteria. |
| Coding agents (Codex, Claude Code, Antigravity, Cursor, Gemini CLI, custom CLIs) | Write or review changes in a session. A harness connects that session to a task, claim and isolated worktree. |

```text
Human or agent A ── claim task A ── worktree A ─┐
Human or agent B ── claim task B ── worktree B ─┴─► stage candidate
                                                        │
                                           isolated verification + gate
                                                        │
TaskBoard DAG ◄── settle task ◄── review if required ◄── exact-head merge
      │
      └── release dependent work
```

In v1.0.0, the Monochrome Slate & Signal TaskBoard provides 4-column Kanban, dense list and interactive dependency DAG views (with a docked isolated-tasks tray), a 4-tier Task Inspector with A2A wake timeline, per-category progress cards and drill-down (`OPS`/`UI`/`CORE`/…), Project Settings and System Runtime, and a project-aware Worker prompt generator. Each SQLite database owns its isolated cold-object CAS for independent backup and pruning. *Note: the Web UI labels are currently in Simplified Chinese; see the [bilingual view map](docs/guides/taskboard.md#ui-views-and-bilingual-map).* [TaskBoard guide](docs/guides/taskboard.md) · [Storage layout](docs/concepts/storage.md)

## Try a delivery in five minutes

Prerequisites: **Git 2.38+** (required for worktree-free `git merge-tree --write-tree`) and **Python 3.12+**. DCP uses only the Python standard library at runtime.

```sh
git clone https://github.com/PingqiLi/dev-control-plane.git
cd dev-control-plane
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
dcp demo
```

Watch a failing `unittest` leave `main` at its original commit. The demo fixes the implementation, verifies the new commit, advances `main` and unlocks `T-2`. Run `dcp demo --serve` for a fresh demo with a live browser board. [Receipts and cleanup](docs/getting-started/local-demo.md)

## Bring your own repository

In any Git checkout with at least one commit, start Core and register the repository. Use the task ID returned by task creation (`T-1` below assumes a fresh project):

```sh
dcp up
dcp init
dcp doctor
dcp status
dcp guide
dcp task add --title "Document how to run tests" --paths README.md --ac "README includes the test command"
dcp task claim --id T-1 --harness human --worktree
```

Change into the returned `worktree_path` and run `dcp task context --id T-1`. The `paths` field is a plan. When `dcp guide` permits parallel plans, two tasks can name and edit the same file in separate worktrees. DCP checks the actual changes against the latest target at land. [How path coordination works](docs/guides/path-coordination.md)

Edit `README.md` and commit the change there. Run `dcp land --wait` from that worktree, check `operation.state = succeeded` and `task_completion.state`, then sync your primary checkout with `git pull --ff-only dcp-local <DEFAULT_BRANCH>` (using `default_branch` from the `dcp init` receipt) and prune eligible worktrees with `dcp worktree gc --project <PROJECT_ID> --apply` (recently squash-merged worktrees may remain until eligible).

- **Connect coding agents to your repo:** drop our copy-paste template into your repo's `AGENTS.md` / `CLAUDE.md` — [Agent setup guide](docs/getting-started/agent-setup.md)
- **Full repository onboarding & troubleshooting:** [Onboard a repository](docs/getting-started/onboard-a-repository.md) · [Worker workflow](docs/guides/worker-workflow.md)

![TaskBoard showing tasks grouped by state](docs/assets/taskboard-preview.png)

![DAG showing dependencies between tasks](docs/assets/dag-preview.png)

## Stability in 1.0

| Tier | Capabilities |
| --- | --- |
| Stable | TaskBoard (Kanban / List / DAG / Category Progress), exclusive and shared path leases, local sandbox and Docker verification through RunSpec. |
| Stable | Exact-head delivery and uncertain-operation recovery, pre-land routing and independent post-land acceptance through the review policy. |
| Stable | Git-versioned solution cards, deterministic T+0 Patrol bottleneck board, consistent state backup and restore. |
| Beta / experimental | Compound automatic distillation and governance, cross-host pull runner. |

[Contribute](CONTRIBUTING.md) · [Report a vulnerability privately](SECURITY.md) · [MIT license](LICENSE)
