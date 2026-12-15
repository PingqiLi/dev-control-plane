"""Shell-safe follow-up commands and concise CLI help grouping."""
import os
from pathlib import Path
import shlex

CLI_HELP_EPILOG = (
    "Command groups (start with `dcp guide` inside any registered checkout):\n"
    "  Daily agent workflow : guide, task, project explain, land, status, worktree\n"
    "  Subagents & A2A coord: agent (recommended), msg, res, coord, harness (low-level runner)\n"
    "  Verify & review      : verify, deliver (low-level non-task CAS), acceptance, compound, pr, schedule, patrol\n"
    "  Setup, ops & recovery: init, up, demo, doctor, mirror, hook, project, operations, recover, notify,\n"
    "                         serve, worker, runner, backup, restore\n"
    "\n"
    "Run `dcp <command> --help` for subcommands and exact flags."
)


def connection_flags(db=None, config=None, core_url=None, token_env=None):
    if db is None and config is None and core_url is None:
        config = os.environ.get("DCP_CONFIG") or None
    argv = []
    if db is not None:
        argv.extend(["--db", str(Path(db).expanduser().absolute())])
    if config is not None:
        argv.extend(["--config", str(Path(config).expanduser().absolute())])
    if core_url is not None:
        argv.extend(["--core-url", core_url])
    if token_env is not None:
        argv.extend(["--token-env", token_env])
    return argv


def command(args, *words):
    flags = connection_flags(*(getattr(args, name, None) for name in ("db", "config", "core_url", "token_env")))
    return shlex.join(["dcp", *flags, *map(str, words)])


def task_command(args, pid, tid, action, *words):
    return command(args, "task", action, "--project", pid, "--id", tid, *words)


def ack_command(args, pid, tid, revision, token):
    return task_command(args, pid, tid, "ack", "--rev", revision, "--claim-token", token)


def author_hints(args, pid, packet):
    tid = packet["task_id"]
    if conflict := packet.get("path_conflict"):
        from ..core.tasks.author_packet import release_args
        conflict["next_action"] = command(args, *release_args(packet, conflict))
    if packet.get("spec_changed") and packet.get("claim_token"):
        packet["next_action"] = ack_command(args, pid, tid, packet["spec_rev"], packet["claim_token"])
    elif packet.get("escalation_kind") == "rework_arbitration" and packet.get("decision_id"):
        packet["next_action"] = task_command(args, pid, tid, "decision", "--decision-id",
                                             packet["decision_id"], "--action", "<chosen-action>")
    elif packet.get("open_findings"):
        # The packet already carries the repair and retest instructions.
        # Counter-evidence is optional and must refer to a specific open ID.
        for finding in packet["open_findings"]:
            if finding.get("status") == "insufficient_evidence":
                packet["optional_rebuttal"] = task_command(
                    args, pid, tid, "rebuttal", "--finding-id", finding["finding_id"],
                    "--commit", "<candidate-sha>", "--evidence", "<verified-evidence>",
                )
                break
