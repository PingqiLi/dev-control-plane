"""Task and delivery receipts leave authority in the binding, including on stderr."""
import json
import shlex

import pytest

from dcp.cli import main
from dcp.cli.client import CoreHttpClient
from dcp.cli.main import build_parser
from dcp.cli.receipt_safety import public_receipt

MARKER = "synthetic-claim-marker"
REMOTE = ["--core-url", "http://example.test"]


def test_nested_and_embedded_credentials_are_projected_without_mutating_binding():
    packet = {"history": [{"claim_token": MARKER}, {"expected_claim_token": "another-test-token"}],
              "note": f"retry --claim-token='{MARKER}' or --claim-token token-in-text",
              "message": 'error {"claim_token": "json-only-marker"}',
              "more": ["echo " + MARKER, "another-test-token"], "operation_id": "op-1"}
    projected = public_receipt(packet)
    text = json.dumps(projected)
    assert not any(value in text for value in (MARKER, "another-test-token", "token-in-text", "json-only-marker"))
    assert packet["history"][0]["claim_token"] == MARKER
    assert projected["operation_id"] == "op-1"


def test_raw_success_is_opt_in_and_does_not_affect_following_calls(monkeypatch, capsys):
    packet = {"task": {"task_id": "T-1", "state": "claimed", "context": {"claim_token": MARKER},
                       "claim_token": MARKER}}
    monkeypatch.setattr(CoreHttpClient, "request", lambda *a, **kw: packet)
    for flags in ([], ["--raw"], []):
        assert main([*REMOTE, "task", "show", "--project", "demo", "--id", "T-1", *flags]) == 0
        output = capsys.readouterr()
        assert (MARKER in output.out) == bool(flags) and not output.err
        assert json.loads(output.out)["task"]["task_id"] == "T-1"


@pytest.mark.parametrize("flags", [[], ["--raw"]])
def test_timeout_keeps_original_operation_but_never_emits_credentials(monkeypatch, capsys, tmp_path, flags):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DCP_NO_AUTO_MIRROR_SYNC", "1")
    calls = []
    def response(self, method, path, payload=None, **kwargs):
        calls.append(method)
        return {"operation": {"operation_id": "op-1", "state": "running", "kind": "deliver",
                              "payload": {"task_id": "T-1", "claim_token": MARKER},
                              "result": {"diagnostic": "retry " + MARKER}}}
    monkeypatch.setattr(CoreHttpClient, "request", response)
    assert main([*REMOTE, "land", "--project", "demo", "--task", "T-1", "--claim-token", MARKER,
                 "--commit", "a"*40, "--wait", "0.01", *flags]) == 5
    output = capsys.readouterr()
    assert not output.out and MARKER not in output.err and "claim_token" not in output.err
    receipt = json.loads(output.err)
    assert receipt["code"] == "wait_timeout" and calls.count("POST") == 1
    follow = build_parser().parse_args(shlex.split(receipt["follow_up_command"])[1:])
    assert (follow.command, follow.operation) == ("status", "op-1")
    assert main(shlex.split(receipt["follow_up_command"])[1:]) == 0
    status = capsys.readouterr()
    assert MARKER not in status.out + status.err
    assert json.loads(status.out)["operation"]["state"] == "running"


def test_unknown_worktree_error_preserves_recovery_not_the_claim(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(CoreHttpClient, "request", lambda *a, **kw: {
        "task": {"project_id": "demo", "task_id": "T-1", "state": "claimed", "claim_token": MARKER}})
    def fail(*args, **kwargs):
        raise RuntimeError("binding failed for " + MARKER)
    monkeypatch.setattr("dcp.cli.local_delivery.create_worktree", fail)
    assert main([*REMOTE, "task", "claim", "--project", "demo", "--id", "T-1",
                 "--owner", "developer", "--harness", "human", "--worktree"]) == 1
    out = capsys.readouterr()
    assert not out.out and MARKER not in out.err
    err = json.loads(out.err)
    assert err["claim_active"] and err["code"] == "worktree_setup_failed"
    assert "task show" in err["next_action"] and "T-1" in err["next_action"]


def test_bound_action_never_falls_back_to_an_unfenced_operator_write(monkeypatch, capsys):
    seen = []
    def response(self, method, path, payload=None, **kwargs):
        seen.append((method, payload))
        return {"task": {"state": "ready"}}
    monkeypatch.setattr(CoreHttpClient, "request", response)
    args = [*REMOTE, "task", "requeue", "--project", "demo", "--id", "T-1"]
    monkeypatch.setattr("dcp.cli.local_delivery._author_binding", lambda *a: None)
    assert main([*args, "--bound"]) == 1 and not seen
    assert "no matching local claim" in capsys.readouterr().err
    monkeypatch.setattr("dcp.cli.local_delivery._author_binding", lambda *a: {"claim_token": MARKER})
    assert main([*args, "--bound"]) == 0 and seen[-1][1]["claim_token"] == MARKER
    assert main(args) == 0 and seen[-1][1]["claim_token"] is None
    assert MARKER not in capsys.readouterr().out
