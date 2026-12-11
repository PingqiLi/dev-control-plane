# Connect an agent harness

AgentHarness groups four capability objects. `identity` resolves the session that owns work. `hooks` connects session events. `wake` addresses an existing session. `headless_run` invokes a worker or read-only reviewer. The built-in names are `codex`, `claude-code` (alias `claude`), `antigravity`, `generic` and `http_llm` (plus `human` for interactive terminal claims). Capabilities vary by host and installed tools.

| Built-in harness | Session env var | Notes |
| --- | --- | --- |
| `codex` | `CODEX_THREAD_ID` (UUID, required) | Auto-detected in Codex sessions; `--owner` cannot override a missing UUID. |
| `antigravity` | `ANTIGRAVITY_CONVERSATION_ID` (UUID, required) | Auto-detected in Antigravity sessions; `--owner` cannot override a missing UUID. |
| `claude-code` (`claude`) | `CLAUDE_CODE_SESSION_ID` | Auto-read when set; otherwise pass `--owner <SESSION_ID>`. |
| `generic` | `DCP_THREAD_ID` (or custom `session_env`) | Recommended for Cursor, Gemini CLI, Aider or any custom CLI (pass `--owner` or set `DCP_THREAD_ID`). |
| `http_llm` | — | Stateless HTTP reviewer / opt-in read-only consumer backend. |

Install session freshness guards and coordination hooks on supported hosts with `dcp hook install --hosts antigravity,codex` and `dcp coord install-hooks`, then verify with `dcp coord doctor`. For a copy-paste repository `AGENTS.md` template, see [Connect coding agents](../getting-started/agent-setup.md).

## Declare a local reviewer

A project may declare a family, model, aliases and a session environment variable under `[harnesses.orchard_reader]`. See the [advanced manifest](../../examples/advanced-policy/project.toml) for a reviewer profile referencing that name. On the operator's machine, configure an installed command in `~/.config/dcp/harnesses.toml` (or set `DCP_HARNESSES_FILE`):

```toml
[harnesses.orchard_reader]
readonly_cmd = ["/opt/orchard/bin/review", "--model", "{model}", "--workdir", "{workdir}"]
```

Provide an executable that reads the prompt and produces the requested review format. Machine-local settings own executable commands, wake drivers, API endpoints and credential variable names. Within the review policy, give reviewer profiles a family. Automatic author-aware routing uses complementary families when available. To pin a reviewer, disable `auto_route_by_author` and set `default_reviewers` in the relevant review section.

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
