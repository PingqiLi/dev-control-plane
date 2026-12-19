# Connect coding agents to your repository

After registering a repository with `dcp init`, give your coding agents a short, explicit contract so they always claim work in an isolated worktree, follow the project’s path policy, and land commits through verified compare-and-swap instead of pushing directly to `main`.

## 1. Drop-in template for your repository (`AGENTS.md` / `CLAUDE.md`)

Copy the block below into your repository's `AGENTS.md`, `CLAUDE.md`, or `.cursorrules` and replace `<PROJECT_ID>` if you want an explicit project flag (inside a repo anchored with `.dcp.toml`, DCP infers the project automatically):

````markdown
## Delivery workflow (Dev Control Plane)

This repository is coordinated through Dev Control Plane (DCP). Do not edit code directly in the primary checkout and do not push directly to the target branch.

1. **Load the live project contract first:**
   ```sh
   dcp guide
   ```
   Read the returned task authority, path policy, allowed category labels, verification rules and delivery command. Refresh the guide when resuming from a saved prompt.

2. **Pick or claim one task in an isolated worktree:**
   ```sh
   dcp task next --limit 1
   dcp task claim --id <TASK_ID> --harness <HARNESS> --worktree --author-model <MODEL>
   ```
   Change into the returned `worktree_path`, then read the current task context before editing:
   ```sh
   dcp task context --id <TASK_ID>
   ```
   If `compound_lessons` are returned, read every lesson's `mechanism` and `check` before writing code and re-verify them before landing.

3. **Implement and test in the bound worktree**
   - Under adaptive parallel paths, ordinary code paths need no `--paths` declaration; the default author context omits ordinary paths and lists only authorized protected/sensitive paths (not a file fence). Read `global_conventions`, `upstream_dependencies`, and `downstream_dependents` in task context to preserve cross-layer contracts end-to-end.
   - When the live guide permits parallel plans, independent top-level DAG tasks can run concurrently in separate worktrees even if they touch the same file, shared interface, or refactor (upstream prerequisites of high-priority goals/gates automatically inherit priority in `dcp task next` and `dcp task orchestrate`). Check the current claim receipt for actual reservations.
   - When the guide confirms automatic delivery, related changes need no extra path commands or hooks. Read any `path_advisory`. Protected files still require explicit authorization. Otherwise follow the declared scope and the guide's listed exceptions.
   - Run targeted tests inside the worktree and commit your changes.

4. **Land and wait for the verified receipt:**
   For remote canonical repositories, push your candidate commit to a staging ref first (`git push <remote> HEAD:refs/staging/<TASK_ID>`); local `dcp init` checkouts stage `dcp-local` automatically.
   ```sh
   dcp land --wait --commit <SHA> --task <TASK_ID> --claim-token <TOKEN>
   ```
   Wait until `operation.state` is `succeeded` and inspect `task_completion.state` (`done` or `awaiting_acceptance`). Follow the original operation during a path wait. If a wait times out, run the receipt's `follow_up_command`. For a parallel merge conflict or combined integration failure, read the attached intervening task contracts (`conflict_context` / `delivery_conflict`) and reconcile both tasks' requirements in the original worktree before retesting and resubmitting (escalate genuine contradictions).

5. **Escalate or block instead of guessing:**
   - Ambiguous requirement or design choice:
     ```sh
     dcp task escalate --id <TASK_ID> --claim-token <TOKEN> --reason "Requirement needs operator decision" --question "Which option should be implemented?" --option "Option A::apply_guidance_and_requeue" --option "Option B::apply_guidance_and_requeue"
     ```
   - External dependency not ready:
     ```sh
     dcp task block --id <TASK_ID> --claim-token <TOKEN> --reason "Waiting for upstream schema release"
     ```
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
