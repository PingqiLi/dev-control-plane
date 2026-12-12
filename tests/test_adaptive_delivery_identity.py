"""Task delivery authority must survive the HTTP, queue, verification and ref boundaries."""
from dataclasses import replace
import json
import threading
import time
from urllib.error import HTTPError
from urllib.parse import quote

import pytest

from dcp.core import Authenticator, TaskSpec
from dcp.server import CoreHttpClient, WorkerPool, create_http_server
from test_land_fencing import _git, _init_bare_and_work, _push_branch_commit
from test_path_scope_option_c import _setup_app


ROOT = "/v1/projects/demo/"


class Delivery:
    def __init__(self, directory):
        self.bare, self.work, self.base = _init_bare_and_work(directory)
        self.head = self.commit("candidate")
        self.app = _setup_app(directory, self.bare)
        grant = "test-delivery-principal"
        self.app.auth = Authenticator.from_dict({"principals": [{
            "name": "member", "token_env": "MEMBER", "projects": ["demo"],
            "scopes": ["deliver:submit", "tasks:write", "tasks:read", "operations:read"],
        }]}, environ={"MEMBER": grant})
        self.server = create_http_server(self.app, host="127.0.0.1", port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.client = CoreHttpClient(f"http://127.0.0.1:{self.server.server_port}", token=grant, timeout=8)
        self.board = self.app.tasks
        self.board.add_task("demo", TaskSpec("A", "Work", owned_paths=("init.txt",)))
        self.board.add_task("demo", TaskSpec("B", "Peer", owned_paths=("peer.py",)))
        self.peer = self.claim("B")

    def commit(self, branch):
        return _push_branch_commit(self.work, self.base, branch, {"init.txt": f"{branch}\n"}, branch)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.app.db.close()

    def mode(self, name):
        spec = self.app.projects.get("demo").spec
        self.app.projects.update_config(replace(spec, config={**spec.config, "tasks": {"path_mode": name}}))

    def claim(self, tid="A"):
        return self.client.request("POST", ROOT + f"tasks/{tid}/claim",
                                   {"owner_thread": tid, "harness": "codex", "lease_seconds": 600})["task"]

    def submit(self, **extra):
        return self.client.request("POST", ROOT + "land", {"task_id": "A", "commit_sha": self.head, **extra})

    def denied(self, **extra):
        with pytest.raises(HTTPError) as caught:
            self.submit(**extra)
        response = json.loads(caught.value.read())
        assert caught.value.code == 409 and response["error"] in ("stale_claim", "conflict"), response
        assert self.peer["claim_token"] not in json.dumps(response)
        assert not self.app.ops.list(project_id="demo")

    def finish(self, queued):
        oid = queued["operation"]["operation_id"]
        assert WorkerPool(self.app).run_once(project_id="demo", operation_id=oid, run_maintenance=False)
        return self.client.request("GET", ROOT + "operations/" + quote(oid, safe=""))["operation"]

    def unchanged(self, before, *, no_ci=True):
        assert _git(self.bare, "rev-parse", "main") == self.base
        assert self.board.get("demo", "A") == before
        assert self.board.get("demo", "B").to_dict() == self.peer
        assert not before.context.get("delivery_fence")
        with self.app.db.read() as conn:
            assert not conn.execute("SELECT 1 FROM merge_intents").fetchone()
            if no_ci:
                assert not conn.execute("SELECT 1 FROM verification_runs").fetchone()
                assert not conn.execute("SELECT 1 FROM pre_land_records").fetchone()


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    item = Delivery(tmp_path)
    try:
        yield item
    finally:
        item.close()


@pytest.mark.parametrize("mode", ["strict", "adaptive"])
def test_authority_requires_active_matching_claim_even_with_advisory_metadata(delivery, mode):
    d = delivery
    d.mode(mode)
    ready = d.board.get("demo", "A")
    assert ready.state == "ready"
    d.denied()
    d.denied(claim_token=d.peer["claim_token"])
    d.unchanged(ready)
    token = d.claim()["claim_token"]
    before = d.board.get("demo", "A")
    if mode == "adaptive":
        d.board.observe_paths("demo", "A", claim_token=token, paths=["init.txt"])
    for payload in ({}, {"claim_token": "   "}, {"claim_token": "not-a-real-token"},
                    {"claim_token": d.peer["claim_token"]},
                    {"claim_token": None, "owner_thread": "A", "expected_owner_gen": before.context["owner_gen"],
                     "changed_files_verified": True, "changed_files": [], "path_domains": {"domains": ["x"]}}):
        d.denied(**payload)
        d.unchanged(before)
    with d.app.db.write() as conn:
        conn.execute("UPDATE tasks SET claim_lease_until=? WHERE project_id='demo' AND task_id='A'", (time.time()-1,))
    expired = d.board.get("demo", "A")
    d.denied(claim_token=token)
    d.unchanged(expired)


@pytest.mark.parametrize("mode", ["strict", "adaptive", "legacy"])
def test_matching_claim_passes_and_replay_keeps_one_settlement(delivery, mode):
    d = delivery
    d.mode(mode)
    token = d.claim()["claim_token"]
    queued = d.submit(claim_token=token)
    assert not d.submit(claim_token=token)["created"]
    operation = d.finish(queued)
    assert operation["state"] == "succeeded", operation.get("error")
    assert operation["result"]["task_completion"]["state"] == "done"
    assert _git(d.bare, "show", "main:init.txt") == "candidate"
    assert d.submit(claim_token=token)["operation"]["operation_id"] == operation["operation_id"]
    assert d.board.get("demo", "B").to_dict() == d.peer
    with d.app.db.read() as conn:
        assert conn.execute("SELECT count(*) FROM merge_intents").fetchone()[0] == 1


@pytest.mark.parametrize("claim_first", [False, True])
def test_legacy_tokenless_callers_still_deliver_when_ownership_is_unchanged(delivery, claim_first):
    d = delivery
    if claim_first:
        d.claim()
    op = d.finish(d.submit())
    assert op["state"] == "succeeded", op.get("error")
    assert d.board.get("demo", "A").state == "done"
    assert _git(d.bare, "show", "main:init.txt") == "candidate"


@pytest.mark.parametrize("mode", ["strict", "adaptive"])
@pytest.mark.parametrize("claim_first", [False, True])
def test_legacy_submission_cannot_be_grandfathered_into_enforced_mode(delivery, mode, claim_first):
    d = delivery
    if claim_first:
        d.claim()
    queued = d.submit()
    d.mode(mode)
    before = d.board.get("demo", "A")
    result = d.finish(queued)
    assert result["state"] == "failed", result
    d.unchanged(before)


@pytest.mark.parametrize("mode", ["strict", "adaptive"])
def test_claim_expiring_in_queue_is_rejected_before_verification(delivery, mode):
    d = delivery
    d.mode(mode)
    token = d.claim()["claim_token"]
    queued = d.submit(claim_token=token)
    with d.app.db.write() as conn:
        conn.execute("UPDATE tasks SET claim_lease_until=0 WHERE task_id='A'")
    before = d.board.get("demo", "A")
    op = d.finish(queued)
    assert op["state"] == "failed" and op["result"]["ownership_lost"] is True
    d.unchanged(before)


@pytest.mark.parametrize("change", ["external_spec", "restrict_policy"])
@pytest.mark.parametrize("mode", ["strict", "adaptive"])
def test_new_ack_or_policy_after_real_verification_does_not_authorize_an_older_request(
    delivery, monkeypatch, change, mode,
):
    d = delivery
    d.mode(mode)
    token = d.claim()["claim_token"]
    queued = d.submit(claim_token=token)
    original = d.app.verifier.run_for_project
    snapshots = []

    def race(*args, **kwargs):
        actual = original(*args, **kwargs)
        assert actual.status == "passed"
        if change == "external_spec":
            d.client.request("PATCH", ROOT + "tasks/A",
                             {"acceptance": ["Confirm the new behavior"], "reason": "new requirement"})
            # A stale acknowledgment is rejected. A valid new acknowledgment
            # must still leave the previously verified candidate ineligible.
            with pytest.raises(HTTPError) as stale:
                d.client.request("POST", ROOT + "tasks/A/ack-spec", {"claim_token": token, "expected_rev": 1})
            assert stale.value.code == 409
            d.client.request("POST", ROOT + "tasks/A/ack-spec", {"claim_token": token, "expected_rev": 2})
        else:
            d.mode("read_only")
        snapshots.append(d.board.get("demo", "A"))
        return actual

    with monkeypatch.context() as patch:
        patch.setattr(d.app.verifier, "run_for_project", race)
        old = d.finish(queued)
    assert len(snapshots) == 1, old.get("error")
    assert old["state"] == "failed" and not (old.get("result") or {}).get("delivered"), old
    d.unchanged(snapshots[0], no_ci=False)
    if change == "restrict_policy":
        d.mode(mode)
    fresh = d.commit("updated")
    retried = d.finish(d.submit(claim_token=token, commit_sha=fresh))
    assert retried["state"] == "succeeded", retried.get("error")
    assert d.app.verifier.latest_for_commit("demo", fresh).status == "passed"
    assert _git(d.bare, "show", "main:init.txt") == "updated"
    assert d.board.get("demo", "B").to_dict() == d.peer
