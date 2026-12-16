# Connect an agent harness

AgentHarness groups four capability objects. `identity` resolves the session that owns work. `hooks` connects session events. `wake` addresses an existing session. `headless_run` invokes a worker or read-only reviewer. The built-in names are `codex`, `claude-code` (alias `claude`), `antigravity`, `generic` and `http_llm` (plus `human` for interactive terminal claims). Capabilities vary by host and installed tools.

| Built-in harness | Session env var | Notes |
| --- | --- | --- |
| `codex` | `CODEX_THREAD_ID` (UUID, required) | Auto-detected in Codex sessions; `--owner` cannot override a missing UUID. |
| `antigravity` | `ANTIGRAVITY_CONVERSATION_ID` (UUID, required) | Auto-detected in Antigravity sessions; `--owner` cannot override a missing UUID. |
| `claude-code` (`claude`) | `CLAUDE_CODE_SESSION_ID` | Auto-read when set; otherwise pass `--owner <SESSION_ID>`. |
| `generic` | `DCP_THREAD_ID` (or custom `session_env`) | Use for a custom CLI (pass `--owner` or set `DCP_THREAD_ID`). |
| `http_llm` | — | Stateless HTTP reviewer / opt-in read-only consumer backend. |

Install session freshness guards and coordination hooks on supported hosts with `dcp hook install --hosts antigravity,codex` and `dcp coord install-hooks`, then verify with `dcp coord doctor`. For a copy-paste repository `AGENTS.md` template, see [Connect coding agents](../getting-started/agent-setup.md).

## Detect installed CLI agents

Run these commands on the machine that will run the reviewers.

```sh
dcp harness detect
dcp harness detect --json
dcp harness detect --print-toml
```

Discovery checks PATH and common user directories such as `~/.local/bin`, `~/.opencode/bin` and `~/.volta/bin`. It includes the native Codex, Claude Code and Antigravity CLIs and these command presets.

| Preset | Executable | Default family | Read-only mode |
| --- | --- | --- | --- |
| `gemini-cli` (alias `gemini`) | `gemini` or `gemini-cli` | `gemini` | Plan approval mode |
| `opencode` | `opencode` | `other` | Plan agent |
| `copilot` | `copilot` | `other` | Read allowed, write and shell denied |
| `cursor-agent` | `cursor-agent` | `other` | Ask mode |
| `aider` | `aider` | `other` | Ask mode with auto-commits disabled |

Use a preset by name in a reviewer profile. Declare it under `[harnesses.<name>]` to include it in the registry inventory and session detection. A local `binary` pins the executable. Local aliases, family, model and environment allowlist override preset defaults. Supplying a custom command replaces the third-party command set, so declare each required mode and allowed credential variable explicitly. Native hosts retain their specialized schema and output handling. Project manifests can supply metadata only.

Copy the suggested tables from `--print-toml` into `~/.config/dcp/harnesses.toml` or the file named by `DCP_HARNESSES_FILE`. The command leaves existing tables alone. When multiple families are present, it suggests reviewer profiles and lists complementary reviewers for each author family. For multi-provider tools with family `other`, suggestions use the model family when DCP recognizes the selected model. Set `family` to match the model you actually use.

Check the CLI version and supported flags before enabling reviews. Gemini CLI needs `--approval-mode plan` and Cursor Agent needs `--mode ask`. Older versions may lack these options. Upgrade or provide a local read-only wrapper in that case. Discovery checks installation and login only. It never tests a prompt or falls back to a less restrictive mode. A CLI mode alone cannot guarantee filesystem isolation.

### Check authentication

`Harness.diagnose()` and `dcp doctor` report the executable and a separate `auth` result with `status`, `detail` and `fix_hint`. The checks inspect credential presence or run a fixed login-status command such as `codex login status`. Each subprocess has a two-second timeout. No prompt is sent, no model tokens are used and status output is discarded.

- `healthy` means the CLI reports a login or local credentials are present. Presence alone cannot verify expiration or provider access.
- `missing` or `unauthenticated` means credentials are absent or the CLI reports a login failure. Follow the fix hint on the execution host and retry.
- `unknown` means the probe was unavailable, timed out or the command has no built-in probe. Check the CLI manually.

## Choose headless permissions

Use `dcp harness run --harness agy --permission workspace_dev --prompt "Run pytest and fix failing tests"` for a local development turn. Direct `harness run` invocations and queued CLI `coord dispatch` requests default to `readonly`, whereas programmatic / TaskBoard `dispatch_workers` launches default to `workspace_dev`. All of them enforce the same [machine-local ceiling](../reference/configuration.md#machine-local-harness-permissions).

| Harness | `readonly` | `workspace_dev` | `workspace_full` |
| --- | --- | --- | --- |
| Antigravity (`agy`) | Sandbox and read-only settings | `auto` mode with OS sandbox and per-run guardrail settings (`deny` destructive/delegation tools plus `allow` fallback) | `auto` with permission checks skipped |
| Claude Code (`claude`) | Read, Grep and Glob | `acceptEdits` with Read, Edit, Write, Grep, Glob and Bash preapproved | `bypassPermissions` |
| Codex | Ephemeral read-only sandbox | `workspace-write` sandbox | `danger-full-access` sandbox |

Antigravity disables slash commands and removes the temporary settings file after the run. Its development settings deny commands such as `git push`, `git reset --hard` and `sudo`, plus delegation, scheduling and browser tools. If headless Antigravity auto-denies a tool and produces no output, DCP fails the run with `tool_permission_denied` and reports `denied_actions`. Development mode can execute arbitrary code through interpreters, builds or Bash. Use a separate sandbox for untrusted projects. Full access can affect files outside the working directory.

For caller-permission inheritance, isolated runs (`scratch` / `worktree`), background waits and model routing across multiple harnesses, use `agent call` (for example `dcp agent call --model gemini-4-neon-high --isolation scratch --bg --prompt "Run pytest"`), then harvest with `agent wait` or continue with `agent call --resume <run_id>`. Inspect detected caller context with `dcp agent whoami` and available targets with `dcp agent list`.

Python callers can use `host.headless_run.run(permission="workspace_dev", prompt=prompt, workdir=path)`. An explicit `permission` takes precedence over `mode`. The legacy `workspace_write` request maps to `workspace_dev`. Set `clamp_permission=True` to accept a lower grant. A missing command for the effective permission fails the run.

## Declare a local reviewer

A project may declare a family, model, aliases and a session environment variable under `[harnesses.orchard_reader]`. See the [advanced manifest](../../examples/advanced-policy/project.toml) for a reviewer profile referencing that name. On the operator's machine, configure an installed command in `~/.config/dcp/harnesses.toml` (or set `DCP_HARNESSES_FILE`):

```toml
[harnesses.orchard_reader]
readonly_cmd = ["/opt/orchard/bin/review", "--model", "{model}", "--workdir", "{workdir}"]
```

Provide an executable that reads the prompt and produces the requested review format. Machine-local settings own executable commands, wake drivers, API endpoints and credential variable names. Within the review policy, give reviewer profiles a family. Automatic author-aware routing uses complementary families when available. To pin a reviewer, disable `auto_route_by_author` and set `default_reviewers` in the relevant review section.

## Connect an ACP agent over stdio

For an agent that speaks Agent Client Protocol (ACP v1), add a table to `~/.config/dcp/harnesses.toml`. Replace the example command and model with the ones your agent supports. The executable must accept newline-delimited JSON-RPC 2.0 on stdin and reserve stdout for protocol messages.

```toml
[harnesses.orchard_acp]
acp_cmd = ["orchard", "acp", "--model", "{model}"]
model = "orchard-small"
max_permission = "workspace_dev"
env_allowlist = ["ORCHARD_API_KEY"]
session_env = "ORCHARD_SESSION_ID"
wake_driver = "acp"

[harnesses.antigravity_acp]
acp_cmd = ["agy", "acp"]
family = "gemini"
max_permission = "workspace_dev"

[reviewers.orchard_review]
cli = "orchard_acp"
model = "orchard-small"
family = "other"
```

DCP starts a fresh process and session in the requested work directory for each review or worker run. Before launching the subprocess, DCP resolves the requested permission (`readonly`, `workspace_dev`, legacy alias `workspace_write`, or `workspace_full`) against the harness's machine-local `max_permission` ceiling (default `workspace_dev`) and fails closed when a request exceeds the ceiling unless `clamp_permission=True`. For structured reviews it includes the JSON schema in the prompt and extracts the verdict from the session's assistant text chunks. Use the optional `{mode}` argument if your launcher needs to select a sandbox.

During a turn, DCP evaluates every ACP `session/request_permission` callback against the effective permission level, the resolved `workdir` and any optional `allowed_paths` globs:

- **`readonly`**: selects `allow_once` only for `read` and `search` tool calls without mutating inputs or sensitive out-of-workspace credential targets; denies all edits, deletions, moves, shell executions and unknown kinds.
- **`workspace_dev`**: allows in-workdir `read`/`search`, `edit`/`delete`/`move` strictly inside `workdir` (and within `allowed_paths` when provided), and ordinary local dev/test/read-only git `execute` commands; rejects `..` traversal, out-of-workdir absolute paths, symlink escapes outside `workdir`, `.git` metadata edits, unscoped mutating tools and destructive shell patterns (`rm`, `sudo`, `git push`, `git reset --hard`, `curl|sh`, sensitive host paths).
- **`workspace_full`** (opt-in via machine-local `max_permission = "workspace_full"`): allows expanded local dev and loopback service test commands while still blocking catastrophic system destruction and path/secret escapes.

Every ACP run receipt includes `requested_permission`, `effective_permission`, `ceiling`, `clamped` and a bounded, strictly sanitized `permission_decisions` audit list (`tool_kind`, `decision`, `reason_code` — never prompts, file contents, command arguments or secrets). DCP offers no client filesystem or terminal services; combine ACP evaluation with OS or container isolation when running untrusted code.

Omit `wake_driver` to leave this custom harness hook-only. For ACP wakes the agent must advertise `loadSession` and have access to the recipient's persisted session from the relay's working directory. DCP loads that exact session, applies the read-only permission policy and sends only the fixed coordination notice. It never creates a replacement session. A completed prompt confirms `turn_started`. An explicit queue acknowledgement (`queued = true` in the prompt result) yields `wake_enqueued`. Launch or load failure yields `failed`. If the connection drops or times out after sending, inspect the session before retrying an `uncertain` wake.

## Package a new implementation

Implement the four slots and give the harness a unique name. Publish an object or a zero-argument factory returning it through the extension's entry point:

```toml
[project.entry-points."dcp.harnesses"]
orchard = "orchard_agent:build_harness"
```

Install the package on the host that uses it. Test resolution with `HarnessRegistry().resolve("orchard")`, including missing credentials, duplicate aliases and read-only operation. [Protocol](../../src/dcp/harnesses/protocol.py) · [Harness tests](../../tests/test_agent_harnesses.py)

## Route a message to a harness and model

DCP's mailbox routes by task or session across Harness × Model combinations. For example, a Codex worker can message a Claude Code session, a Gemini model through a configured HTTP reviewer, an Antigravity session or a custom CLI. Declare custom harness metadata in `[harnesses.<name>]` and configure the host command for the generic adapter (`GenericHarnessAdapter`). Only advertised capabilities can deliver an external wake or run a headless review. The mailbox remains readable when a wake fails.

`AgentIdentity` describes the harness, model, family, session ID, host ID and capabilities. Register the session with `POST /v1/coordination/endpoints/register` and renew it before its TTL expires. Relays use these `coord_endpoints` registrations when claiming work. Install a user relay with `dcp coord install-service --dry-run` to preview the local backend. To opt in to read-only, stateless answers, run a consumer for a specific harness and model. The original message ID fences duplicate replies and the hop-depth limit bounds automated conversations.

For messages from a claimed task, use `--claim-token` with `--from-task` to attest ownership and `--strict-sender` to require attestation. A sender can wait for a particular reply kind with `dcp msg wait --reply-to <MESSAGE_ID> --kind reply`. If the relay reports an uncertain external wake, inspect the recipient session and record the verified outcome. [Consumer, relay and reconciliation examples](../reference/cli.md#messages-and-relay-operation)
