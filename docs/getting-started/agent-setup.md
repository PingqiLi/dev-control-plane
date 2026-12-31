# Connect coding agents to your repository

After registering a repository with `dcp init`, give your coding agents a short, explicit contract so they always claim work in an isolated worktree, follow the project’s path policy, and land commits through verified compare-and-swap instead of pushing directly to `main`.

## 1. Drop-in template for your repository (`AGENTS.md` / `CLAUDE.md`)

Copy the block below into your repository's `AGENTS.md`, `CLAUDE.md`, or `.cursorrules` (inside a repo anchored with `.dcp.toml`, DCP infers the project automatically):

````markdown
## Delivery workflow (Dev Control Plane)

For read-only orientation use `dcp guide --compact`. Before task changes, claims or delivery, read `dcp guide` for the current project policy and command examples. Refresh it after handoff. Use the configured task authority and mirror through DCP.

1. From the primary checkout run `dcp task claim --id <TASK_ID> --harness <HARNESS> --worktree --author-model <MODEL>`. Confirm `claim_bound`, then change into `worktree_path`. Keep raw receipts private and follow repository output filters.
2. Run `dcp task context --id <TASK_ID>`. Check the contract, dependencies, conventions, `path_guidance`, any `path_advisory`, `compound_lessons` and `compound_mount.catalog`. Recheck a changed contract before acknowledging it.
3. Work and test in that worktree. Follow the live path policy and actual leases. Parallel plans allow independent tasks to edit the same file. Protected changes still need authorization. Integrate both contracts on a real conflict and retest.
4. Follow the guide's staging and land commands with the actual author model. Never push directly to a protected branch. Track the original operation on timeout and verify uncertain effects before retrying. Check task completion separately from the merge.
5. For a claimed task, use the bound worktree for decisions and external waits. Use `--bound` on `task escalate` and `task block`.
````

You can also open the **Worker 指令** button in the TaskBoard sidebar footer to switch between two project-aware prompt modes: **常规并行 Worker** (auto-claim up to 4 ready tasks in parallel or target a specific Task ID) and **目标闭环 Goal Prompt** (closed-loop multi-agent controller targeting a Milestone / Goal anchor or custom Task IDs until verified `done`).

## 2. Harness identity and owner matrix

Every task claim records the claiming harness (`--harness` or `DCP_HARNESS`) and session owner (`--owner` or session environment variable):

| Tool / Actor | `--harness` value | Session identity env var | `--owner` needed? |
| --- | --- | --- | --- |
| Codex CLI | `codex` | `CODEX_THREAD_ID` (UUID, required) | No — auto-read from `CODEX_THREAD_ID`; cannot be bypassed with `--owner` |
| Antigravity | `antigravity` | `ANTIGRAVITY_CONVERSATION_ID` (UUID, required) | No — auto-read from `ANTIGRAVITY_CONVERSATION_ID`; cannot be bypassed with `--owner` |
| Claude Code | `claude-code` (alias `claude`) | `CLAUDE_CODE_SESSION_ID` | Optional — auto-read when `CLAUDE_CODE_SESSION_ID` is set; otherwise pass `--owner <SESSION_ID>` |
| Human terminal | `human` | — | Optional with `--worktree` (falls back to OS user / `git user.name`); required without `--worktree` |
| Cursor / Gemini CLI / Aider / custom CLI | `generic` (or custom `[harnesses.<name>]`) | `DCP_THREAD_ID` (or custom `session_env`) | Optional when `DCP_THREAD_ID` is set; otherwise pass `--owner <SESSION_ID>` |

For Cursor, Gemini CLI, or custom terminal tools, set defaults once in your shell profile or agent wrapper:

```sh
export DCP_HARNESS=generic
export DCP_THREAD_ID="cursor-session-01"
```

## 3. Optional session hooks & cross-agent wakeups

DCP can guard agent sessions against stale checkouts (including compaction-resilient 5-event guard re-injection across `SessionStart`, `SubagentStart`, `PostCompact`, `UserPromptSubmit` and `PreToolUse` on `codex` and `claude-code`) and wake idle sessions when peer messages or operator decisions arrive:

```sh
dcp hook install --hosts antigravity,codex,claude-code
dcp hook status
dcp coord doctor
dcp coord install-hooks
```

To run a background host relay so agents across different harnesses (`codex`, `claude-code`, `antigravity`, custom CLIs) can wake each other, preview the service setup first:

```sh
dcp coord install-service --backend systemd --host-id build-host --dry-run
```

For custom harness declarations, headless read-only reviewers, and A2A message routing, see [Connect an agent harness](../extending/harnesses.md) and [Coordinate workers](../guides/coordination.md).
