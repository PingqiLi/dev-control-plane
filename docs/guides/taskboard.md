# Read the TaskBoard

Open the UI URL printed by `dcp up` or `dcp demo --serve`. The Web UI uses the **Monochrome Slate & Signal** design system (with system / light / dark SVG theme switching) and adapts automatically to each project's configured capabilities.

> **UI language note:** The built-in Web UI labels are currently written in **Simplified Chinese**. Use the bilingual mapping table below if you are navigating in English.

![Project board with tasks grouped by state](../assets/taskboard-preview.png)

## UI views and bilingual map

| View (English) | UI label (中文) | What to look for | Related CLI |
| --- | --- | --- | --- |
| Inbox | 待我处理 | Items awaiting operator attention: escalations, uncertain operations, blocked goal heads and manual acceptance. | `dcp task list --state escalated` |
| Tasks | 全部任务 | Ready work, active owners, held path leases and blocked tasks in 4-column Kanban, dense List or interactive DAG layout. | `dcp task next --limit 5` |
| Goal Must-Do | 准入必做 | Shown when a `goal_catalog` is configured; tracks open tasks tied to release-gate goals. | `dcp task list --state ready` |
| AI Review | AI 复审 | Pre-land and post-land review queues, verdicts and batch reports (shown when review policy is enabled). | `dcp acceptance status` |
| Progress & Scorecard | 进度概览 / 准入计分卡 | Overall completion bar, **per-category progress cards** (`OPS` / `UI` / `CORE` / …) with `?category=<CAT>` drill-down, and optional goal-catalog capability groups. | `dcp task progress` |
| Delivery | 验证与合入 | Real-time verification/merge queue, active path leases held by workers, and recent delivery receipts. | `dcp operations list --limit 10` |
| Compound | 知识沉淀 | Distilled solution cards, pending proposals, signal collection and 30-day empirical ROI (shown when Compound is enabled). | `dcp compound status` |

## Choose work for a goal

Use `dcp task next --milestone release-v1 --limit 4` with an ID from
`dcp task progress`. To select a goal directly, run
`dcp task next --anchor REL-1,REL-2 --limit 4`. Each anchor includes its
transitive prerequisites. Add `--scope-label area:docs` to include other
tasks by label. `--scope-exclude-label deferred` removes only supplemental
matches and leaves prerequisites in scope.

Selection applies the scope before ranking candidates and reserving their
paths. Active leases from the whole project still apply. Existing `--label`
and `--env` filters narrow the result further. An empty scope yields no tasks.
An unknown milestone or explicit anchor returns an error. Omit the scope
options to query project-wide work.

## Prefer work that can unblock another task

Set `impact_scheduling = true` in the project manifest's `[tasks]` section to
apply one ordering rule to ready work, remote pre-land claims and automatic
acceptance batches. The setting requires the boolean value `true`. Omitting it
keeps the existing queue order.

A pending task counts toward a candidate only if that candidate is its last
unfinished prerequisite. A separate external block or a second unresolved
prerequisite contributes zero. Candidates that unlock goals come first, then
goals themselves, then candidates that unlock other work. Priority and the
stage's tie-breakers resolve ties. After an hour waiting, eligible items take
precedence in arrival order within their lane. Ready queue age uses the task's
last update as an estimate. Remote review uses queue creation time and
acceptance uses entry into the acceptance queue.

Remote reviewers compare the first 32 eligible queue entries, keeping gated
work ahead of shadow work and excluding the reviewer's own submissions.
The usual claim, path, signoff, retry and cooldown checks still apply.
The post-land batch keeps a place for an aged ordinary task when there are
at least two slots.

Inspect `context.scheduling` in the next-task response, `scheduling` in a
remote review claim or `trigger.scheduling` in `dcp acceptance status` for
the reason, age and counts of directly unlocked tasks and goals. These are
read-only estimates. Selecting a candidate never reserves a path or completes
a dependency.

## Layouts, DAG tray and keyboard shortcuts

Inside **全部任务 (Tasks)**, switch freely between three layouts (and group by status, dependency/milestone, or domain category):

- **看板 (4-column Kanban)** — Ready / In Progress / Awaiting Acceptance / Done columns with live worker badges.
- **列表 (Dense list)** — Compact scannable rows grouped by status, milestone/dependency, or semantic category (`按状态 / 按依赖·里程碑 / 按领域`).
- **依赖图 (Interactive DAG)** — Zoomable/pannable dependency graph with scope filters (`仅未完成 / 含已完成前置 / 全部`), vertical/horizontal orientation, redundant-edge toggle, minimap, and a **docked bottom isolated-tasks tray** (`独立任务 (N)`) so tasks without dependency edges stay one click away without scrolling off the canvas.

![DAG view showing dependency chains](../assets/dag-preview.png)

### Open a session on a Mac

Click the underlined session on an Inbox decision, a task card or its Inspector
to open the full session ID on this Mac. The rest of the card still opens the
task. The browser may ask to open an application. Other devices and unsupported
owners keep the plain labels.

- **Codex** opens the local thread through `codex://threads/<uuid>`. The app
  that handles Codex links must have access to that thread.
- **Antigravity desktop** uses the optional [DCP Session Opener](../../scripts/macos/SessionOpener.swift).
  From a source checkout with the Xcode command line tools, run
  `scripts/macos/install-session-opener.sh` once. The installer builds
  `~/Applications/DCP Session Opener.app` and registers
  `dcp-session://antigravity/<uuid>` for the current user. To switch directly,
  allow the app in System Settings → Privacy & Security → Accessibility.
  The helper selects the matching sidebar link by ID. If permission is off,
  the sidebar entry is hidden or the desktop UI has changed, the helper
  offers to copy the title from the local conversation index for a manual
  search. If the title is unavailable it offers the ID instead.

The helper runs only when invoked. It sends no messages and opens no network
listener. Remove it from Accessibility and move the app to Trash to uninstall.

### Global keyboard shortcuts

| Key | Action |
| --- | --- |
| `k` | Jump to **Kanban** board from any view |
| `b` | Toggle **Board / List** layout |
| `g` | Jump to interactive **Dependency DAG** |
| `/` | Focus task search |
| `⌘1` – `⌘9` | Switch registered projects directly |
| `↑` / `↓` | Step through tasks while the Task Inspector is open |

## Category progress cards & drill-down

Every project — including repositories without a `goal_catalog` — automatically renders **按类别进度 (Category Progress)** cards in **进度概览 (`?view=scorecard`)**. Tasks are grouped using the same semantic category rules as `[[task_display_prefixes]]` (e.g. `CORE`, `PIPE`, `UI`, `CLI`, `OPS`), showing segmented status bars and open-first sorting.

Click any category card to open its focused drill-down view (`?view=scorecard&category=<CAT>`), inspect unfinished vs completed tasks, jump straight to any task's Inspector, or click **在任务看板查看 →** to open the domain-grouped board scrolled directly to that category. Projects with a non-scored `goal_catalog` (`progress_mode = "tasks"`) show both category cards and capability groups side by side without weighted point clutter.

## Sidebar chrome, settings and Worker prompt

- **Top bar:** DCP brand mark + three-state SVG theme switch (`system` / `light` / `dark`, also applied to the DAG canvas).
- **Bottom global section:** **系统运行 (`/ui/system`)** shows cross-project service uptime, worker pool, host CPU/memory capacity, SQLite/WAL/CAS storage and security policy (requires global `projects:read`).
- **Project Settings (`/ui/projects/{pid}?view=settings`):** Inspect effective policy and value sources, simulate which verification/review/signoff rules match a file diff, pause/resume the project, or preview TOML diffs for editable toggles. [Settings permissions](../reference/configuration.md#project-settings-permissions)
- **Footer bar:** Primary **Worker 指令** button on the left plus compact icon buttons on the right for GitHub sync, board refresh and runtime metadata. The prompt modal supports two modes:
  - **常规并行 Worker:** Generates a project-aware prompt for auto-picking up to 4 conflict-free tasks (`--limit 4`), or targets a single task when an optional **Task ID** is supplied.
  - **目标闭环 Goal Prompt:** Choose either a configured **Milestone / highlighted Goal target** (whose scope is the union of `anchor_tasks` and their DAG prerequisites plus supplemental `include_labels`, minus `exclude_labels`) or a **Custom anchor task ID** target (`自定义目标任务 ID`, accepting one or more comma-separated anchor task IDs to drive their prerequisite closure directly).

## Inspect a task and settle a wake

Clicking any task opens the **4-tier Task Inspector**:

1. **Header & primary action bar** — state/priority badges, state-appropriate primary actions and one-click task prompt copy.
2. **Properties card** — owner, planned paths, current reservations, observed files, candidate and delivery evidence, dependencies and labels.
3. **Specification & Acceptance Criteria** — collapsible Markdown spec with one-click copy and numbered acceptance criteria.
4. **Collaboration, verification & history accordions** — review verdicts, completion receipts, **Agent 协作与唤醒记录** (A2A Wake Timeline), and collapsed advanced actions (such as force-rework with confirmation).

**Agent 协作与唤醒记录** shows the eight most recent messages sent or received by the task, identifying sending/receiving harness and model, target host, delivery attempts and mailbox acknowledgment. A failed wake leaves unread mail readable by the recipient. The section expands automatically for failed or uncertain wakes; for **投递结果未明（需人工核实）**, inspect the recipient session and choose **确认已送达** or **标记未送达（保留邮箱可读）** to settle the record without sending a duplicate wake. [Coordination guide](coordination.md)

### Find cards by development domain

In the Compound card index, select a domain to see cards it owns and cards that refer to it. The selector separates primary and related counts. The global index counts each project and card ID pair once per role. Combine the domain with a project, status or topic search. Clear the filters to see the entire index again.

Open a card to inspect its maintainer, ownership evidence and source path. In a task, the attached checks identify the actual matched files. Older projects without a domain map retain directory badges.


### Inspect parallel changes

The edit form changes only the plan (`paths` in the CLI). Open task details to
compare it with exclusive and shared reservations. A worktree report is advisory.
A verified candidate is tied to its commit, and a settled change is identified by
the delivery receipt. An incomplete receipt is labelled as partial. An absent or
unverified diff remains unknown. Expand a long path list to see the remaining files.

The delivery panel identifies the blocking task or operation while a request is
waiting for paths. DCP rechecks availability after release. A merge conflict goes
back to the author to integrate both changes, rerun checks and resubmit. Only a
decision or uncertain external result requires operator attention.

Card history uses the recorded source of each actual presentation. Opening hints
and development-time additions are distinguished when provenance is available.
Replaying a recommendation or opening the board does not record an exposure.
Copied prompts follow the capabilities advertised by Core. Older versions fall
back to the project guide.
