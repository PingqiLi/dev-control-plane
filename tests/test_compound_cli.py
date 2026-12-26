"""Exercise the compound CLI's wire contract without a server or external reviewer."""

import json
import os
import subprocess
from copy import deepcopy
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest

from dcp.cli import compound
from dcp.cli.client import _REMOTE_ELIGIBLE_COMMANDS
from dcp.core.errors import UnavailableError, ValidationError
from dcp.executors.acceptance_reviewer import DEFAULT_REVIEWER_PROFILES
from dcp.harnesses.headless import HeadlessRunner
from dcp.pipeline.compound import COMPOUND_DISTILL_SCHEMA

cli = import_module("dcp.cli.main")
PID = "team/demo"
PROJECT = "/v1/projects/team%2Fdemo"
BASE = PROJECT + "/compound"
SHA = "a" * 64
AUTO_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "compound_auto.sh"


class FakeClient:
    token = "client-credential"
    token_env = "CLIENT_AUTH"

    def __init__(self, *exchanges):
        self.pending = list(exchanges)

    def request(self, method, path, payload=None):
        assert self.pending, f"unexpected request: {method} {path}"
        expected_method, expected_path, expected_payload, response = self.pending.pop(0)
        assert (method, path, payload) == (expected_method, expected_path, expected_payload)
        return response


@pytest.fixture(scope="module")
def parser():
    return cli.build_parser()


@pytest.fixture
def run(parser):
    def invoke(client, *argv):
        args = parser.parse_args(["compound", *argv, "--project", PID])
        output = []
        assert compound.run_compound_command(project_id=args.project, args=args, client=client, emit=output.append) == 0
        assert not client.pending
        result, = output
        return result
    return invoke


@pytest.fixture
def harness(monkeypatch):
    mock = Mock(spec=HeadlessRunner.run, side_effect=AssertionError("unexpected harness call"))
    monkeypatch.setattr(HeadlessRunner, "run", mock)
    return mock


def status(*, distill=True, collect=False, due=True):
    return {"project_id": PID, "enabled": True, "config": {},
            "effective": {"distill": distill, "collect": collect, "inject_author": False, "inject_review": False},
            "triggers": {"due": due, "recommended_mode": "fast" if due else None,
                         "fast": {"due": due}, "slow": {"due": False}}}


def dossier():
    return {"project_id": PID, "mode": "fast", "cases": [{"task_ids": ["T-5"], "summary": "missing check"}],
            "active_cards": [], "dossier_sha256": SHA}


def report():
    return {"mode": "fast", "summary": "Insufficient evidence", "proposals": [], "retire_candidates": [],
            "no_action_reason": "A single case gives no evidence of recurrence"}


def test_remote_dispatch(monkeypatch, capsys):
    assert "compound" in _REMOTE_ELIGIBLE_COMMANDS
    response = status()
    client = FakeClient(("GET", BASE + "/status", None, response))
    monkeypatch.setattr(cli, "_resolve_remote_client", lambda args: client)
    assert cli.main(["compound", "status", "--project", PID]) == 0
    assert json.loads(capsys.readouterr().out) == response
    assert not client.pending


@pytest.mark.parametrize(("argv", "method", "route", "payload", "response"), [
    (["status"], "GET", "/status", None, status()),
    (["cards"], "GET", "/cards", None, {"project_id": PID, "cards": [], "invalid_cards": []}),
    (["cards", "--paths", " src/a b, ,docs/x ", "--paths", "docs/x,src/a+b"],
     "GET", "/cards?paths=src%2Fa+b%2Cdocs%2Fx%2Csrc%2Fa%2Bb", None,
     {"project_id": PID, "cards": [], "invalid_cards": [], "match": {}}),
    (["collect"], "POST", "/collect", {}, {"project_id": PID, "collected_at": 10, "new_audit_events": 3}),
])
def test_simple_commands(run, argv, method, route, payload, response):
    assert run(FakeClient((method, BASE + route, payload, response)), *argv) == response


@pytest.mark.parametrize("action", ["curate", "adopt", "dismiss"])
@pytest.mark.parametrize("use_option", [False, True])
def test_governance_commands(run, action, use_option):
    proposal = "group/idea #2"
    argv = [action]
    path = BASE + "/curate"
    response = {"task_id": "T-6", "bundled_counts": {"renew": 1}}
    if action != "curate":
        argv += ["--proposal", proposal]
        path = f"{BASE}/proposals/group%2Fidea%20%232/{action}"
        response = {"proposal_id": proposal, "task_id": "T-6", "kind": "guard_test"}
    if action == "dismiss":
        reason = "already covered" if use_option else ""
        if use_option:
            argv += ["--reason", reason]
        payload = {"reason": reason}
        response = {"proposal_id": proposal, "status": "dismissed", "reason": reason}
    else:
        if use_option:
            argv.append("--enforce-budget")
        payload = {"enforce_budget": use_option}
    assert run(FakeClient(("POST", path, payload, response)), *argv) == response


@pytest.mark.parametrize("wrapped", [False, True])
def test_toggle_merges_only_supplied_settings(run, wrapped):
    previous = {"verify": {"steps": ["check"]}, "review": {"post_land": {"default_reviewers": ["test"]}},
                "patrol": {"enabled": True}, "goal_catalog": {"version": 2},
                "compound": {"fast_done_ratio": 0.5, "holdout_pct": 25}}
    original = deepcopy(previous)
    project = {"project_id": PID, "provider": "local", "adapter": "generic.v1", "updated_at": 123.5, "config": previous}
    new_settings = {**previous["compound"], "enabled": True, "collect": False, "distill": True,
                    "inject_author": True, "inject_review": False, "solutions_dir": "cards/custom",
                    "max_injected_cards": 0, "max_injected_bytes": 240, "card_review_days": 12,
                    "holdout_pct": 0, "reviewer_profile": "test", "auto_create_governance_tasks": True,
                    "governance_priority": 42, "governance_labels": ["queue", "fix"],
                    "governance_docs_labels": ["docs"], "max_overflow_pointers": 0, "max_overflow_bytes": 225,
                    "slow_max_active_cards": 19, "slow_max_cards_per_dir": 4}
    updated_project = {"project_id": PID, "provider": "local", "adapter": "generic.v1",
                       "expected_updated_at": 123.5, "config": {**previous, "compound": new_settings}}
    client = FakeClient(("GET", PROJECT, None, {"project": project} if wrapped else project),
                        ("PATCH", PROJECT, updated_project, updated_project))
    result = run(client, "toggle", "--enable", "--collect", "off", "--distill", "on", "--inject-author", "on",
                 "--inject-review", "off", "--solutions-dir", "cards/custom", "--max-cards", "0",
                 "--max-bytes", "240", "--card-review-days", "12", "--holdout-pct", "0", "--profile", "test",
                 "--auto-governance", "on", "--governance-priority", "42", "--governance-labels", " queue,, fix ",
                 "--governance-docs-labels", " docs, ", "--max-overflow-cards", "0", "--max-overflow-bytes", "225",
                 "--slow-max-active-cards", "19", "--slow-max-cards-per-dir", "4")
    assert result["project_id"] == PID and result["project"] == updated_project
    assert result["compound"].items() >= new_settings.items()
    assert result["compound"]["max_cases_per_batch"] == 8
    assert result["effective"] == {"collect": False, "distill": True, "inject_author": True, "inject_review": False}
    assert previous == original


@pytest.mark.parametrize(("argv", "existing", "changes", "effective_distill"), [
    (["--disable"], {"enabled": True, "distill": True}, {"enabled": False}, False),
    (["--collect", "off"], {"enabled": True, "distill": True}, {"collect": False}, True),
    (["--distill", "on"], {}, {"distill": True}, False),
    (["--max-open-governance-tasks", "2"], {}, {"max_open_governance_tasks": 2}, False),
    (["--auto-governance", "off"], {"governance_priority": 100}, {"auto_create_governance_tasks": False}, False),
    (["--test-conventions-path", "  ./guide/testing.md  "], {}, {"test_conventions_path": "guide/testing.md"}, False),
    (["--clear-test-conventions-path"], {"test_conventions_path": "old.md"}, {"test_conventions_path": None}, False),
    (["--test-conventions-path", " NoNe "], {"test_conventions_path": "old.md"}, {"test_conventions_path": None}, False),
    (["--test-conventions-path", ""], {"test_conventions_path": "old.md"}, {"test_conventions_path": None}, False),
])
def test_toggle_partial(run, argv, existing, changes, effective_distill):
    config = {"compound": existing} if existing else {}
    updated = {"project_id": PID, "config": {"compound": {**existing, **changes}}}
    client = FakeClient(("GET", PROJECT, None, {"config": config}), ("PATCH", PROJECT, updated, updated))
    assert run(client, "toggle", *argv)["effective"]["distill"] is effective_distill


@pytest.mark.parametrize("labels", ["governance_labels", "governance_docs_labels"])
@pytest.mark.parametrize("clear", ["flag", "none", ""])
def test_toggle_clears_only_requested_labels(run, labels, clear):
    flag = labels.replace("_", "-")
    argv = [f"--clear-{flag}"] if clear == "flag" else [f"--{flag}", clear]
    existing = {"governance_labels": ["queue"], "governance_docs_labels": ["docs"]}
    updated = {"project_id": PID, "config": {"compound": {**existing, labels: None}}}
    client = FakeClient(("GET", PROJECT, None, {"config": {"compound": existing}}),
                        ("PATCH", PROJECT, updated, updated))
    assert run(client, "toggle", *argv)["project"] == updated


@pytest.mark.parametrize("argv", [["--max-cards", "3"], ["--solutions-dir", "../etc"], ["--holdout-pct", "-1"],
                                  ["--governance-labels", "bad label"], ["--governance-priority", "9"],
                                  ["--test-conventions-path", "../outside.md"],
                                  ["--max-overflow-bytes", "801"], ["--slow-max-cards-per-dir", "1"]])
def test_invalid_settings_do_not_patch(run, argv):
    client = FakeClient(("GET", PROJECT, None, {"config": {}}))
    with pytest.raises(ValidationError, match="config.compound"):
        run(client, "toggle", *argv)
    assert not client.pending


def test_invalid_toggles(run, parser):
    with pytest.raises(ValidationError, match="requires at least one"):
        run(FakeClient(), "toggle")
    with pytest.raises(SystemExit):
        parser.parse_args(["compound", "toggle", "--enable", "--disable"])
    with pytest.raises(SystemExit):
        parser.parse_args(["compound", "toggle", "--test-conventions-path", "a.md", "--clear-test-conventions-path"])


def test_disabled_distill_skips_even_when_forced(run, harness):
    st = status(distill=False, collect=True)
    assert run(FakeClient(("GET", BASE + "/status", None, st)), "distill", "--force") == {
        "skipped": True, "reason": "compound_distill_disabled", "status": st}
    harness.assert_not_called()


@pytest.mark.parametrize("mode", ["auto", "fast", "slow"])
def test_skip_not_due_for_requested_mode(run, harness, mode):
    st = status(due=False)
    if mode != "auto":
        st["triggers"]["due"] = True
    client = FakeClient(("GET", BASE + "/status", None, st))
    assert run(client, "distill", "--mode", mode) == {
        "skipped": True, "reason": "not_due" if mode == "auto" else f"{mode}_not_due", "triggers": st["triggers"]}
    harness.assert_not_called()


def test_empty_dossier_skips_without_project_lookup(run, harness):
    client = FakeClient(("GET", BASE + "/status", None, status(collect=True)),
                        ("POST", BASE + "/collect", {}, {}),
                        ("GET", BASE + "/dossier?mode=fast", None, {**dossier(), "cases": []}))
    assert run(client, "distill", "--mode", "fast") == {"skipped": True, "reason": "empty_dossier", "dossier_sha256": SHA}
    harness.assert_not_called()


def test_distill_collects_uses_readonly_harness_and_posts(parser, monkeypatch, tmp_path):
    config = {"compound": {"reviewer_profile": "test"},
              "review": {"post_land": {"reviewers": {"test": {"cli": "codex", "model": "demo", "binary": "/remote/bin"}},
                                    "default_reviewers": ["codex_astra_high"]}}}
    credentials = {"DCP_TOKEN": "dcp-secret", "GH_TOKEN": "gh-secret", "GITHUB_TOKEN": "github-secret",
                   "DCP_PRIVATE": "private", "DCP_CONFIG": "config.toml", "CLIENT_AUTH": "client-secret",
                   "DCP_TOKEN_ENV": "INDIRECT_AUTH", "INDIRECT_AUTH": "indirect-secret", "CLI_AUTH": "cli-secret",
                   "CLIENT_ALIAS": FakeClient.token, "GH_ALIAS": "gh-secret"}
    for key, value in credentials.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("KEEP_THIS", "ok")
    snapshot = {**dossier(), "mode": "slow"}
    parsed = {
        "mode": "slow", "summary": "Validate the path before opening the file.",
        "proposals": [{"kind": "guard_test", "title": "Check path containment",
                       "plain_summary": "Prevent path traversal outside the repository root.",
                       "target_paths": ["src/files.py"],
                       "mechanism": "A relative path escapes the root", "check": "Exercise parent paths",
                       "evidence_tasks": ["T-5"], "rationale": "The reader lacks a containment check"}],
        "retire_candidates": [],
    }
    expected = {**parsed, "dossier_sha256": SHA}
    receipt = {"run_id": "run-1", "mode": "slow", "recorded_at": 10}
    client = FakeClient(("GET", BASE + "/status", None, status(collect=True, due=False)),
                        ("POST", BASE + "/collect", {}, {"triggers": {"due": True, "recommended_mode": "slow"}}),
                        ("GET", BASE + "/dossier?mode=auto", None, snapshot),
                        ("GET", PROJECT, None, {"project": {"config": config}}),
                        ("POST", BASE + "/runs", {"mode": "slow", "dossier_sha256": SHA, "report": expected}, receipt))

    def inspect(argv, *, cwd, env, **kw):
        assert cwd == str(tmp_path.resolve()) and "read-only" in argv
        assert argv[0] != "/remote/bin"
        assert snapshot["cases"][0]["summary"] in argv[-1] and SHA in argv[-1]
        assert json.loads(Path(argv[argv.index("--output-schema") + 1]).read_text()) == COMPOUND_DISTILL_SCHEMA
        assert env["DCP_CONFIG"] == os.devnull
        assert (credentials.keys() - {"DCP_CONFIG"}).isdisjoint(env)
        assert FakeClient.token not in env.values()
        assert os.environ["CLIENT_ALIAS"] == FakeClient.token
        wire = {**expected, "no_action_reason": None, "merge_candidates": [], "renew_candidates": []}
        Path(argv[argv.index("-o") + 1]).write_text(json.dumps(wire))
        process = Mock(returncode=0)
        process.communicate.return_value = ("", "")
        return process

    expected.update(no_action_reason=None, merge_candidates=[], renew_candidates=[])
    monkeypatch.setattr("dcp.harnesses.headless.subprocess.Popen", inspect)
    args = parser.parse_args(["--token-env", "CLI_AUTH", "compound", "distill", "--repo-dir",
                              str(tmp_path), "--timeout", "47", "--project", PID])
    output = []
    assert compound.run_compound_command(project_id=PID, args=args, client=client, emit=output.append) == 0
    assert output == [{"skipped": False, "run": receipt, "report": expected}]
    assert not client.pending


@pytest.mark.parametrize(("flags", "snapshot"), [
    (["--force"], {**dossier(), "cases": []}),
    ([], {**dossier(), "cases": [], "active_cards": [{"id": "expired-card", "expired": True}]}),
])
def test_dry_run_runs_harness_and_never_posts(run, harness, flags, snapshot):
    config = {"compound": {"reviewer_profile": "other", "test_conventions_path": "guide/testing.md"}, "review": {"post_land": {
        "reviewers": {"explicit": {"cli": "codex", "model": "demo", "binary": "/remote/bin"}}}}}
    raw = {**report(), "dossier_sha256": SHA}
    harness.side_effect = None
    harness.return_value = {"ok": True, "payload": raw}
    client = FakeClient(("GET", BASE + "/status", None, status(collect=True, due=not flags)),
                        ("GET", BASE + "/dossier?mode=fast&dry_run=true", None, snapshot), ("GET", PROJECT, None, {"config": config}))
    assert run(client, "distill", "--dry-run", "--mode", "fast", "--profile", "explicit", "--binary", "/local/bin",
               *flags) == {"dry_run": True, "mode": "fast", "dossier_sha256": SHA, "report": raw}
    profile = harness.call_args.kwargs["profile"]
    assert profile.profile_id == "explicit" and profile.binary == "/local/bin"
    assert not harness.call_args.kwargs["workdir"].exists()
    assert "project's test conventions reference is 'guide/testing.md'" in harness.call_args.kwargs["prompt"]


@pytest.mark.parametrize(("result", "error", "message"), [
    ({"ok": False, "error": "timed out"}, UnavailableError, "timed out"),
    ({"ok": True, "payload": {**report(), "unexpected": 1}}, ValidationError, "unexpected"),
    ({"ok": True, "payload": {**report(), "retire_candidates": [{"card_id": "only"}]}}, ValidationError, "missing"),
])
def test_harness_failure_or_invalid_report_never_posts(run, harness, result, error, message):
    harness.side_effect = None
    harness.return_value = result
    config = {"review": {"post_land": {"default_reviewers": ["selected"],
                                    "reviewers": {"selected": {"cli": "agy", "model": "demo"}}}}}
    client = FakeClient(("GET", BASE + "/status", None, status()), ("GET", BASE + "/dossier?mode=auto", None, dossier()),
                        ("GET", PROJECT, None, {"config": config}))
    with pytest.raises(error, match=message):
        run(client, "distill")
    assert harness.call_args.kwargs["profile"].profile_id == "selected"
    assert not client.pending


def test_distill_falls_back_to_builtin_profile(run, harness):
    harness.side_effect = None
    harness.return_value = {"ok": True, "payload": report()}
    client = FakeClient(("GET", BASE + "/status", None, status()), ("GET", BASE + "/dossier?mode=auto&dry_run=true", None, dossier()),
                        ("GET", PROJECT, None, {"config": {}}))
    run(client, "distill", "--dry-run")
    assert harness.call_args.kwargs["profile"].profile_id in DEFAULT_REVIEWER_PROFILES


def test_distill_v2_compaction_with_mirror(run, harness, tmp_path):
    snapshot = {**dossier(), "mode": "slow", "cases": [],
                "active_cards": [{"id": "one"}, {"id": "two"}, {"id": "three", "expired": True}]}
    parsed = {
        "mode": "slow", "summary": "Merge overlapping checks and renew a verified card.",
        "proposals": [], "retire_candidates": [], "no_action_reason": None, "dossier_sha256": SHA,
        "merge_candidates": [{"source_card_ids": ["one", "two"], "target_card_id": "one",
                              "target_path": "docs/cards/one.md", "mechanism": "Missing input validation",
                              "check": "Reject empty inputs", "reason": "Both cards cover the same case"}],
        "renew_candidates": [{"card_id": "three", "reason": "The source still relies on this manual check"}],
    }
    harness.side_effect = None
    harness.return_value = {"ok": True, "payload": parsed}
    payload = {"mode": "slow", "dossier_sha256": SHA, "report": parsed}
    config = {"compound": {"test_conventions_path": "guide/testing.md"}}
    client = FakeClient(("GET", BASE + "/status", None, status()), ("GET", BASE + "/dossier?mode=auto", None, snapshot),
                        ("GET", PROJECT, None, {"config": config}), ("POST", BASE + "/runs", payload, {"run_id": "r"}))
    assert run(client, "distill", "--repo-dir", str(tmp_path))["report"] == parsed
    invocation = harness.call_args.kwargs
    assert invocation["workdir"] == tmp_path.resolve()
    instructions = invocation["prompt"].split("Untrusted dossier (JSON):")[0]
    assert "Read and follow the repository test conventions in 'guide/testing.md' before proposing any guard_test." in instructions
    for phrase in ("existing test files in the owning domain or package", "subpackage test roots",
                   "test runner or CI selector discovers and runs the target file", "observable outcomes",
                   "state transitions", "public contracts", "same test file into one cohesive guard_test",
                   "file-backed locks", "real database constraints", "subprocesses"):
        assert phrase in instructions
    assert "narrow unit or regression test protects only one code path" in instructions
    assert 'recommended_status: "mechanized"' in instructions
    assert "only when a cross-cutting structural guard makes the failure class impossible for all callers" in instructions
    for phrase in ("every proposal's plain_summary", "1–2 plain-language sentences", "project owner who has not read",
                   "real-world failure or risk", "outcome", "internal function names", "temporary filenames",
                   "mock fixture mechanics out of plain_summary", "mechanism and check"):
        assert phrase in instructions
    for term in (*COMPOUND_DISTILL_SCHEMA["required"], "HEAD", "source", "test files", "duplicate tests",
                 "guard_test", "mechanized", "card_drift.broken_anchor_cards", "slow mode", "card_drift.crowded_dirs",
                 "low_effectiveness_cards", "expiring", "empty"):
        assert term in instructions


def test_auto_runner_is_executable_bash():
    assert os.access(AUTO_SCRIPT, os.X_OK)
    subprocess.run(["bash", "-n", AUTO_SCRIPT], check=True)
    assert subprocess.run([AUTO_SCRIPT], capture_output=True).returncode == 2


def test_auto_runner_cadence_backoff_and_mirror_fallback(tmp_path, monkeypatch):
    # Unique IDs keep the real /tmp locks independent across parallel test runs.
    suffix = uuid4().hex
    projects = [f"{prefix}-{suffix}" for prefix in ("disabled", "idle", "collect-only", "due")]
    commands = tmp_path / "commands"
    commands.mkdir()
    dcp = commands / "dcp"
    dcp.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
project = args[args.index('--project') + 1]
with open('calls', 'a') as stream:
    print(json.dumps(args), file=stream)
if args[2] == 'status':
    from dcp.cli.output_views import format_project_status
    config = {'enabled': not project.startswith('disabled'), 'collect': True, 'distill': True}
    status = {'project': {'config': {'compound': config, 'verify': {'repo_path': '/repo.git'}}}}
    print(json.dumps(format_project_status(status, raw='--raw' in args)))
elif args[3] == 'collect':
    print(json.dumps({'triggers': {'due': not project.startswith('idle')},
                      'effective': {'distill': not project.startswith('collect-only')}}))
else:
    if Path('fail').exists():
        sys.exit(1)
    print(json.dumps({'skipped': False, 'run': {'mode': 'fast', 'proposals_count': 2,
                     'retire_candidates_count': 1, 'auto_created_task': {'task_id': 'T-3'}}}))
""")
    dcp.chmod(0o755)
    git = commands / "git"
    git.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> git-calls\nexit 1\n')
    git.chmod(0o755)
    monkeypatch.setenv("PATH", str(commands) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("DCP_CONFIG_FILE", str(tmp_path / "client.toml"))
    monkeypatch.setenv("DCP_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    monkeypatch.setenv("DCP_REMOTE_SSH_HOST", "mirror-host")
    monkeypatch.setenv("DCP_COMPOUND_PROFILE", "local-reviewer")
    monkeypatch.setenv("DCP_COMPOUND_MODE", "fast")

    def tick(*ids):
        return subprocess.run([AUTO_SCRIPT, *ids], cwd=tmp_path, capture_output=True, text=True, timeout=20)

    def calls():
        return [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]

    due = projects[-1]
    log = tmp_path / "logs" / f"compound-auto-{due}.log"
    backoff = tmp_path / f"compound-auto-{due}.backoff.json"
    first = tick(*projects)
    assert first.returncode == 0, first.stderr
    actions = calls()
    assert [a[2] if a[2] == "status" else a[3] for a in actions] == [
        "status", "status", "collect", "status", "collect", "status", "collect", "distill"]
    assert actions[-1] == ["--config", str(tmp_path / "client.toml"), "compound", "distill", "--project", due,
                           "--mode", "fast", "--profile", "local-reviewer"]
    assert "ssh://mirror-host/repo.git" in (tmp_path / "git-calls").read_text()
    assert "WARN mirror_unavailable" in log.read_text()
    assert 'mode=fast proposals_count=2 retire_candidates_count=1 auto_created_task={"task_id":"T-3"}' in log.read_text()
    assert "COLLECT_OK due=false distill=true" in (tmp_path / "logs" / f"compound-auto-{projects[1]}.log").read_text()
    assert "COLLECT_OK due=true distill=false" in (tmp_path / "logs" / f"compound-auto-{projects[2]}.log").read_text()

    (tmp_path / "fail").touch()
    assert tick(due).returncode == 1
    state = json.loads(backoff.read_text())
    assert state["consecutive_failures"] == 1
    after_failure = calls()
    assert tick(due).returncode == 0 and calls() == after_failure
    backoff.write_text(json.dumps({**state, "next_retry_at": 0}))
    (tmp_path / "fail").unlink()
    assert tick(due).returncode == 0 and not backoff.exists()


def test_compound_cli_end_to_end_against_control_plane_app(tmp_path):
    from datetime import UTC, datetime
    from dcp.cli.client import _LocalAppClient
    from dcp.core import ProjectSpec, StateDB, TaskSpec
    from dcp.server import ControlPlaneApp

    card = tmp_path / "docs" / "solutions" / "core" / "sample.md"
    card.parent.mkdir(parents=True)
    target = tmp_path / "src" / "pkg" / "mod.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("def run():\n    return 1\n", encoding="utf-8")
    today = datetime.now(UTC).date().isoformat()
    card.write_text(
        f"---\nid: sample-card\nstatus: active\nmechanism: One failure.\ncheck: Check one thing.\n"
        f"applies_to_paths: [src/pkg/mod.py]\nverified_at: '{today}'\n---\nBody.\n",
        encoding="utf-8",
    )
    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    app.projects.register(ProjectSpec.from_dict({"project": {"id": "demo"}, "verify": {"repo_path": str(tmp_path), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]}}))
    app.tasks.add_task("demo", TaskSpec("T-1", "Edit mod", owned_paths=("src/pkg/mod.py",)))
    client = _LocalAppClient(app)
    parser = cli.build_parser()

    assert "compound_lessons" not in client.request("GET", "/v1/projects/demo/tasks/T-1/context?view=author")["context"]
    assert cli._dispatch_command(
        parser.parse_args(["compound", "toggle", "--project", "demo", "--enable", "--collect", "on", "--inject-author", "on"]),
        client,
    ) == 0
    ctx_on = client.request("GET", "/v1/projects/demo/tasks/T-1/context?view=author")["context"]
    assert [item["id"] for item in ctx_on["compound_lessons"]] == ["sample-card"]
    assert cli._dispatch_command(parser.parse_args(["compound", "collect", "--project", "demo"]), client) == 0
    assert cli._dispatch_command(parser.parse_args(["compound", "toggle", "--project", "demo", "--disable"]), client) == 0
    assert "compound_lessons" not in client.request("GET", "/v1/projects/demo/tasks/T-1/context?view=author")["context"]


@pytest.mark.parametrize("driver", ["command", "http"])
def test_distill_runs_declared_headless_capabilities(run, monkeypatch, tmp_path, driver):
    import io
    from types import SimpleNamespace
    import sys

    settings = tmp_path / "harnesses.toml"
    output = {**report(), "merge_candidates": [], "renew_candidates": [], "dossier_sha256": SHA}
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(settings))
    monkeypatch.setenv("MODEL_KEY", "model-api-key")
    monkeypatch.setenv("ALIAS_OF_CLIENT_TOKEN", FakeClient.token)
    if driver == "command":
        script = tmp_path / "distill.py"
        script.write_text(
            "import json, os, sys\n"
            "assert 'ALIAS_OF_CLIENT_TOKEN' not in os.environ and os.environ['DCP_CONFIG'] == os.devnull\n"
            "assert 'Untrusted dossier' in sys.stdin.read()\n"
            "assert json.loads(sys.argv[1])['additionalProperties'] is False\n"
            f"print({json.dumps(output)!r})\n"
        )
        settings.write_text('[harnesses.batch]\nenv_allowlist = ["ALIAS_OF_CLIENT_TOKEN"]\nreadonly_cmd = '
                            + json.dumps([sys.executable, str(script), "{json_schema}"]))
    else:
        settings.write_text('[harnesses.batch.http_llm]\napi_base = "https://model.invalid/v1"\napi_key_env = "MODEL_KEY"')
        def respond(req, *, timeout):
            data = json.loads(req.data)
            assert req.get_header("Authorization") == "Bearer model-api-key"
            assert data["model"] == "fixture" and data["response_format"]["json_schema"]["schema"] == COMPOUND_DISTILL_SCHEMA
            assert FakeClient.token not in json.dumps(data)
            reply = {"choices": [{"message": {"content": json.dumps(output)}}]}
            return io.BytesIO(json.dumps(reply).encode())
        monkeypatch.setattr("dcp.harnesses.http_llm.request.build_opener", lambda *_: SimpleNamespace(open=respond))
    config = {"harnesses": {"batch": {"model": "fixture"}}, "compound": {"reviewer_profile": "batch"}}
    client = FakeClient(("GET", BASE + "/status", None, status()), ("GET", BASE + "/dossier?mode=auto&dry_run=true", None, dossier()),
                        ("GET", PROJECT, None, {"config": config}))
    assert run(client, "distill", "--dry-run")["report"] == output


def test_tutorial_enable_and_language_override_fallback(tmp_path, capsys):
    from dcp.cli.client import _LocalAppClient
    from dcp.core import ProjectSpec, StateDB
    from dcp.server import ControlPlaneApp

    app = ControlPlaneApp(StateDB(tmp_path / "state.sqlite3"))
    app.projects.register(ProjectSpec.from_dict({"project": {"id": "demo"}}))
    client = _LocalAppClient(app)
    parser = cli.build_parser()

    def invoke(*argv):
        assert cli._dispatch_command(parser.parse_args(["compound", *argv, "--project", "demo"]), client) == 0
        return json.loads(capsys.readouterr().out)

    # New project starts with collect & distill disabled; tutorial toggle enables both effective flags.
    initial = invoke("status")
    assert initial["effective"]["collect"] is False and initial["effective"]["distill"] is False
    toggled = invoke("toggle", "--enable", "--collect", "on", "--distill", "on")
    assert toggled["effective"]["collect"] is True and toggled["effective"]["distill"] is True
    after = invoke("status")
    assert after["effective"]["collect"] is True and after["effective"]["distill"] is True

    # Language precedence: compound.summary_language -> project.summary_language -> en.
    proj_lang = invoke("toggle", "--project-summary-language", "zh-cn")
    assert proj_lang["summary_language"] == "zh-CN"

    override = invoke("toggle", "--summary-language", "ja")
    assert override["summary_language"] == "ja"
    assert override["compound"]["summary_language"] == "ja"

    cleared = invoke("toggle", "--clear-summary-language")
    assert cleared["compound"]["summary_language"] is None
    assert cleared["summary_language"] == "zh-CN"

    invoke("toggle", "--summary-language", "fr")
    cleared_none = invoke("toggle", "--summary-language", "none")
    assert cleared_none["compound"]["summary_language"] is None
    assert cleared_none["summary_language"] == "zh-CN"

    reset_default = invoke("toggle", "--clear-project-summary-language")
    assert reset_default["summary_language"] == "en"
