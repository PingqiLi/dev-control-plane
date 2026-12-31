"""Execute the worker docs as callers of the real parser, CLI and project routes."""
import argparse
import itertools
import json
import re
import shlex
import subprocess
from pathlib import Path
from urllib.parse import unquote

import pytest

from dcp.cli.client import _LocalAppClient
from dcp.cli.main import build_parser, main
from dcp.cli.workspace_guard import write_local_claim_state
from dcp.core import ProjectSpec, StateDB
from dcp.server import ControlPlaneApp, CoreHttpClient
from test_acceptance_cas_and_backoff import _make_pass_run
from test_partial_goal_award import _init_bare_catalog_repo, _make_app
from test_pre_land_shadow_review import candidate, run as run_worker


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / "docs/guides/worker-workflow.md"
ACCEPTANCE = ROOT / "docs/concepts/acceptance.md"
CLI_REFERENCE = ROOT / "docs/reference/cli.md"
DOCS = [ROOT / name for name in ("README.md", "AGENTS.md", "CONTRIBUTING.md")]
DOCS += sorted((ROOT / "docs").rglob("*.md"))
DOCS += sorted((ROOT / "examples").rglob("*.md"))
SAMPLE = {
    "PROJECT_ID": "demo", "pid": "demo", "TASK_ID": "T-1", "DECISION_ID": "dec-1",
    "OP_ID": "verify:1", "REV": "2", "VER": "3", "SHA": "a" * 40, "HEAD_SHA": "a" * 40,
    "HARNESS": "codex", "PR_NUMBER": "13", "verified-outcome": "failed",
    "path": "src/example.py", "DB_PATH": "/tmp/db name", "TOKEN": "claim-token",
    "NODE_CODE_1": "O-02", "NODE_CODE_2": "O-03",
}


def examples(markdown):
    # Shell continuations can appear in indented lists, bash blocks and worker prompts.
    joined = re.sub(r"\\\r?\n\s*", " ", markdown)
    for line in joined.splitlines():
        standalone = re.match(r"^\s*(?:\$\s+)?(dcp\s+.+)$", line)
        if standalone:
            yield standalone[1]
        yield from re.findall(r"`(dcp [^`]+)`", line)


def argv(example, **values):
    samples = SAMPLE | values

    def substitute(match):
        key = match[1]
        return str(samples.get(key, key.split("|")[0]))

    executable, *words = shlex.split(example)
    assert executable == "dcp"
    return [re.sub(r"<([^<>]+)>", substitute, word) for word in words]


def make_app(tmp_path, *, provider="local", authority="dcp", catalog=False, prefixes=False):
    cfg = {"task_authority": authority}
    if catalog:
        cfg["goal_catalog"] = {"repo_relpath": "catalog.json", "require_track_label": True,
                               "require_category_label": True}
    if prefixes:
        cfg["task_display_prefixes"] = [{"label": "bad", "prefix": "S"},
                                        {"label": "Dev Tools", "prefix": "DEV"}]
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    app.projects.register(ProjectSpec("demo", provider, "localhost", "demo", "org/demo",
                                      "main", "generic.v1", cfg))
    return app


@pytest.fixture(scope="module")
def parser():
    return build_parser()


def validate(parser, commands):
    for command in commands:
        try:
            parser.parse_args(argv(command))
        except SystemExit as exc:
            if exc.code == 0 and "--help" in argv(command):
                continue
            pytest.fail(f"invalid documented command: {command} (exit {exc.code})")


@pytest.mark.parametrize("document", DOCS, ids=lambda p: str(p.relative_to(ROOT)))
def test_documented_commands_parse(document, parser):
    commands = list(examples(document.read_text()))
    if document in (ROOT / "AGENTS.md", ROOT / "README.md", WORKFLOW, CLI_REFERENCE):
        assert commands
    validate(parser, commands)


def test_cli_reference_inventory(parser):
    commands = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    inventory = CLI_REFERENCE.read_text().split("## Commands\n", 1)[1]
    documented = dict(re.findall(r"^\| `([\w-]+)` \| [^|]+ \| ([^|]*) \|$", inventory, re.M))
    assert documented.keys() == commands.choices.keys()
    for name, group in commands.choices.items():
        subcommands = next((a.choices for a in group._actions if isinstance(a, argparse._SubParsersAction)), {})
        assert set(re.findall(r"`([\w-]+)`", documented[name])) == subcommands.keys()


@pytest.mark.parametrize("provider,authority,catalog,prefixes", list(itertools.product(
    ("local", "github"), ("dcp", "github_mirror"), (False, True), (False, True))))
def test_live_guide_contract(tmp_path, parser, provider, authority, catalog, prefixes):
    app = make_app(tmp_path, provider=provider, authority=authority, catalog=catalog, prefixes=prefixes)
    client = _LocalAppClient(app)
    full = client.request("GET", "/v1/projects/demo/guide")
    compact = client.request("GET", "/v1/projects/demo/guide?compact=true")
    for guide in (full, compact):
        validate(parser, [*guide["commands"].values(), *examples(guide["markdown"])])
        assert "--claim-token" not in json.dumps(guide["commands"]) + guide["markdown"]
        assert parser.parse_args(argv(guide["commands"]["land"])).author_model
        assert guide["task_authority"] == authority
        assert guide["category_labels"] == ([{"label": "Dev Tools", "prefix": "DEV"}] if prefixes else [])
        assert "follow_up_command" in guide["markdown"] and "--wait" in guide["commands"]["land"]
    assert len(json.dumps(compact)) < len(json.dumps(full))
    commands = full["commands"]
    assert ("catalog_governance" in commands) == catalog
    assert ("add_gate" in commands) == catalog
    assert ("--sync-github" in full["markdown"]) == (provider == "github")
    for key in ("add", "add_blocked", "add_sync_github", "add_gate"):
        if key in commands:
            parsed = parser.parse_args(argv(commands[key]))
            assert bool(parsed.labels) == prefixes and bool(parsed.track) == catalog
    if not prefixes:
        assert "T-<N>" in full["markdown"]
    assert ("--pr" in argv(commands["land"])) == (provider == "github")
    assert ("Local-First DCP TaskBoard is the task authority" in full["markdown"]) == (authority == "dcp")


class Caller:
    """Record HTTP-shaped CLI requests and dispatch them to the real in-process service."""
    def __init__(self, app, monkeypatch, capsys, *, remote=True, after_submit=None):
        self.calls = []
        self.capture = capsys
        original = _LocalAppClient.request
        local = _LocalAppClient(app)

        def request(client, method, path, payload=None, **kwargs):
            self.calls.append((method, path, payload))
            result = original(local, method, path, payload)
            if after_submit and path.endswith("/land"):
                after_submit(result["operation"])
            return result

        monkeypatch.setattr(CoreHttpClient if remote else _LocalAppClient, "request", request)
        self.options = ["--core-url", "http://example.test"] if remote else ["--db", str(app.db.path)]
        monkeypatch.setenv("DCP_NO_AUTO_MIRROR_SYNC", "1")
        monkeypatch.setenv("DCP_PROJECT", "demo")

    def invoke(self, example, method, expected_path, *, rc=0, **values):
        self.calls.clear()
        status = main([*self.options, *argv(example, **values)])
        captured = self.capture.readouterr()
        assert status == rc, captured
        assert (method, expected_path) in [(verb, url) for verb, url, _ in self.calls]
        return json.loads(captured.err if rc else captured.out)


@pytest.mark.parametrize("remote", [False, True])
def test_worker_reads_same_receipts(tmp_path, remote, monkeypatch, capsys):
    app = make_app(tmp_path)
    commands = app.dispatch("GET", "/v1/projects/demo/guide").body["commands"]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CODEX_THREAD_ID", "fc5a55e7-4998-46a7-bc06-90a6a1a61a2e")
    caller = Caller(app, monkeypatch, capsys, remote=remote)
    base = "/v1/projects/demo/tasks"
    assert caller.invoke(commands["next"], "GET", base + "/next?limit=5") == {"tasks": []}
    added = caller.invoke(commands["add"], "POST", base)
    tid = added["task"]["task_id"]
    assert "warnings" in added
    task = {"TASK_ID": tid}
    assert caller.invoke(commands["next"], "GET", base + "/next?limit=5")["tasks"][0]["task_id"] == tid
    path = base + "/" + tid
    claimed = caller.invoke(commands["claim"], "POST", path + "/claim", **task)
    token = app.tasks.get("demo", tid).claim_token
    assert token not in json.dumps(claimed)
    assert token and not claimed["claim_bound"]
    bind = build_parser().parse_args(shlex.split(claimed["next_action"])[1:])
    assert bind.bind and bind.task_id == tid
    update = caller.invoke(commands["update"], "PATCH", path, path="src/updated.py", **task)
    assert update["changed"]
    ctx = caller.invoke(commands["context"], "GET", path + "/context?view=author&paths=lean&read_intent=preview", **task)["context"]
    assert ctx["spec_changed"] and ctx["land_checklist"]
    subprocess.run(["git", "init", "-q"], check=True)
    assert write_local_claim_state("demo", tid, token, owner_thread=claimed["task"]["owner_thread"], owner_harness="codex")
    ack = caller.invoke(commands["ack"], "POST", path + "/ack-spec", REV=ctx["spec_rev"], **task)
    assert ack["acked_spec_rev"] == ctx["spec_rev"]
    assert token not in json.dumps(ctx) and "--claim-token" not in ctx["next_action"]
    escalated = caller.invoke(commands["escalate"], "POST", path + "/escalate", **task)["task"]
    did = escalated["context"]["decision_id"]
    question = escalated["context"]["decision_questions"][0]
    selection = {"QUESTION_ID": question["id"], "OPTION_ID": question["options"][0]["id"]}
    assert did and escalated["state"] == "escalated"
    stale = caller.invoke(commands["decision"], "POST", path + "/decision", rc=4, DECISION_ID="stale", **selection, **task)
    assert stale["code"] == "conflict"
    settled = caller.invoke(commands["decision"], "POST", path + "/decision", DECISION_ID=did, **selection, **task)
    assert settled["task"]["state"] == "ready"


def test_catalog_example_creates_a_task_and_rejects_missing_track(tmp_path, monkeypatch, capsys):
    app = make_app(tmp_path, catalog=True, prefixes=True)
    caller = Caller(app, monkeypatch, capsys)
    command = app.dispatch("GET", "/v1/projects/demo/guide").body["commands"]["add"]
    path = "/v1/projects/demo/tasks"
    missing = caller.invoke(command.replace(" --track bug", ""), "POST", path, rc=1)
    assert "track" in missing["message"]
    assert caller.invoke(command, "POST", path)["task"]["task_id"].startswith("DEV-")


def test_documented_land_and_versioned_recovery(candidate, monkeypatch, capsys):
    app, spec, bare, work, _, head = candidate
    spec.config["review"]["pre_land"] = {"mode": "off"}
    spec.config["review"]["post_land"].update(review_scope="all", batch_size=1)
    app.projects.update_config(spec)
    monkeypatch.setenv("DCP_ACCEPTANCE_CHECKPOINT_DIR", str(bare.parent / "checkpoints"))
    claim = app.tasks.claim_task("demo", "T", owner_thread="worker", harness="human")
    commands = app.dispatch("GET", "/v1/projects/demo/guide").body["commands"]
    caller = Caller(app, monkeypatch, capsys, after_submit=lambda operation: run_worker(app, operation))
    monkeypatch.chdir(work)
    assert write_local_claim_state("demo", "T", claim.claim_token)
    receipt = caller.invoke(commands["land"], "POST", "/v1/projects/demo/land", SHA=head,
                            TASK_ID="T", model="test-model")
    request, = [body for _, path, body in caller.calls if path.endswith("/land")]
    assert request["claim_token"] == claim.claim_token and request["author_model"] == "test-model"
    assert claim.claim_token not in json.dumps(receipt)
    assert receipt["operation"]["state"] == "succeeded"
    assert receipt["task_completion"]["state"] == app.tasks.get("demo", "T").state == "awaiting_acceptance"
    assert unquote(caller.calls[-1][1]).endswith("/operations/" + receipt["operation"]["operation_id"])

    # The documented batch command acquires the lease and settles a real snapshot.
    # Only the external reviewer is substituted.
    monkeypatch.chdir(bare)
    monkeypatch.setattr("dcp.executors.acceptance_reviewer.run_reviewer_profile",
                        lambda profile, **_: _make_pass_run("T", reviewer_id=profile.profile_id)[0])
    batch = next(c for c in examples(ACCEPTANCE.read_text()) if c.startswith("dcp acceptance review-batch"))
    result = caller.invoke(batch, "POST", "/v1/projects/demo/acceptance/apply-verdicts")
    assert result["run_id"] and "T" in result["summary"]["settlements"]
    assert app.tasks.get("demo", "T").state == "done"

    app.ops.submit(project_id="demo", operation_id="verify:1", aggregate_key="test", kind="verify",
                   payload={}, authority={})
    op = app.ops.claim_next(worker_id="runner", lease_seconds=60)
    op = app.ops.finish("demo", op.operation_id, op.claim_token, outcome="uncertain")
    path = "/v1/projects/demo/operations/verify%3A1"
    status = caller.invoke(commands["status_operation"], "GET", path)["operation"]
    assert status["state"] == "uncertain"
    assert caller.invoke(commands["resolve"], "POST", path + "/resolve", VER=op.version - 1, rc=4)["code"] == "conflict"
    assert caller.invoke(commands["resolve"], "POST", path + "/resolve", VER=status["version"])["operation"]["state"] == "failed"


def test_documented_acceptance_commands(tmp_path, monkeypatch, capsys):
    commands = list(examples(ACCEPTANCE.read_text()))
    batch = next(c for c in commands if c.startswith("dcp acceptance review-batch"))
    award = next(c for c in commands if c.startswith("dcp acceptance award"))
    app = make_app(tmp_path)
    caller = Caller(app, monkeypatch, capsys)
    assert caller.invoke(batch, "GET", "/v1/projects/demo/acceptance/batch-status")["skipped"]
    repo_dir = tmp_path / "catalog"
    repo_dir.mkdir()
    catalog_app, _ = _make_app(repo_dir, _init_bare_catalog_repo(repo_dir))
    caller = Caller(catalog_app, monkeypatch, capsys)
    result = caller.invoke(award, "POST", "/v1/projects/demo/goal-catalog/award")
    assert result["award"]["awarded"] and result["award"]["node_ids"] == ["O-02", "O-03"]


def test_expire_leases_example_describes_local_lease_recovery():
    workflow = (ROOT / "docs/operations/upgrades-and-recovery.md").read_text().splitlines()
    command = "dcp --db <DB_PATH> recover expire-leases"
    comment = workflow[workflow.index(command) - 1]
    assert comment.startswith("#") and "lease" in comment
    assert "uncertain" not in comment and "resolve" not in comment
