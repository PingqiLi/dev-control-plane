"""Exercise real candidate settlement with a local, single-use test broker."""
import json
import socket
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from dcp.core.contracts import StepResult
from dcp.server.services import elastic_candidate as elastic
from test_land_fencing import _git
from test_pre_land_shadow_review import candidate, run, submit


@contextmanager
def offer(monkeypatch, modify):
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, socket.socket(socket.AF_UNIX) as listener:
        db = SimpleNamespace(path=Path(tmp) / "state.db")
        folder = db.path.parent / "elastic-candidates"
        folder.mkdir(mode=0o700)
        path = folder / "demo.sock"
        listener.bind(str(path))
        path.chmod(0o600)
        listener.listen()
        listener.settimeout(5)
        endpoint = elastic._endpoint
        assert endpoint(db, "demo") == path
        assert endpoint(db, "other") is None
        folder.chmod(0o755)
        assert endpoint(db, "demo") is None
        folder.chmod(0o700)
        monkeypatch.setattr(elastic, "_endpoint", lambda _, pid: endpoint(db, pid))
        messages = []

        def serve():
            with listener.accept()[0] as peer:
                peer.settimeout(5)
                peer.sendall(b"1")
                request = json.loads(peer.makefile("rb").readline())
                plan = request["plan"]
                messages.append(request)
                result = {k: plan[k] for k in ("commit_sha", "project_id", "aggregate_key", "executor")}
                result.update(status="passed", plan_digest=request["digest"], steps=[
                    StepResult(name=c["name"], argv=tuple(c["argv"]), exit_code=0, duration_seconds=.1).to_dict()
                    for c in plan["commands"]
                ])
                reply = {"nonce": request["nonce"], "result": result}
                if modify(reply) != "disconnect":
                    peer.sendall(b".\n" + json.dumps(reply).encode() + b"\n")

        thread = threading.Thread(target=serve)
        thread.start()
        yield messages
        thread.join(6)
        assert len(messages) == 1
        assert "source_repo_path" not in messages[0]["plan"]
        assert "claim_token" not in str(messages[0])


def prepare(candidate):
    app, spec, bare, _, base, head = candidate
    spec.config["review"]["pre_land"]["mode"] = "off"
    spec.config["verify"].update(executor="docker_host", docker_image="local:v1")
    app.projects.update_config(spec)
    return app, bare, base, head


@pytest.mark.parametrize("fail", [True, False])
def test_external_candidate_uses_real_gate_and_exact_plan(candidate, monkeypatch, fail):
    app, bare, base, head = prepare(candidate)

    def result(frame):
        if fail:
            frame["result"]["status"] = "failed"
            frame["result"]["steps"][0].update(exit_code=1, passed=False)

    monkeypatch.setattr(app.verifier, "run_for_project", lambda *a, **kw: pytest.fail("unexpected local rerun"))
    with offer(monkeypatch, result) as messages:
        op = run(app, submit(app, head, task_id="T"))
    assert op.state == ("failed" if fail else "succeeded"), op.error
    assert (_git(bare, "rev-parse", "main") == base) == fail
    passed = app.verifier.find_passing("demo", commit_sha=head, plan_digest=messages[0]["digest"])
    assert bool(passed) == (not fail)
    assert app.verifier.latest_for_commit("demo", head).status == ("failed" if fail else "passed")


@pytest.mark.parametrize("modify", [
    lambda _: "disconnect",
    lambda r: r.update(nonce="different"),
    lambda r: r["result"].update(commit_sha="b"*40),
    lambda r: r["result"].update(plan_digest="c"*64),
    lambda r: r["result"].update(steps=[]),
    lambda r: r["result"]["steps"][0].update(argv=["other"]),
    lambda r: r["result"]["steps"][0].update(cancelled=True),
    lambda r: r["result"]["steps"][0].update(oom_killed=True),
    lambda r: r["result"]["steps"][0].update(exit_code=1),
])
def test_invalid_or_withdrawn_candidate_falls_back(candidate, monkeypatch, modify):
    app, bare, base, head = prepare(candidate)
    local = []
    def fail_local(*args, **kwargs):
        local.append(kwargs["commit_sha"])
        raise RuntimeError("local test failure")
    monkeypatch.setattr(app.verifier, "run_for_project", fail_local)
    with offer(monkeypatch, modify):
        op = run(app, submit(app, head, task_id="T"))
    assert op.state == "failed" and local == [head]
    assert app.verifier.find_passing("demo", commit_sha=head) is None
    assert _git(bare, "rev-parse", "main") == base


def test_no_offload_for_full_or_cancelled():
    spec = SimpleNamespace(config={"verify": {"executor": "docker_host"}})
    op = SimpleNamespace(payload=dict(mode="full", task_id="T", changed_files_verified=True))
    cancel = threading.Event()
    assert elastic.try_candidate(None, spec, None, op, cancel) is None
    cancel.set()
    op.payload["mode"] = "targeted"
    assert elastic.try_candidate(None, spec, None, op, cancel) is None
    with socket.socketpair()[0] as sock:
        assert elastic._receive(sock, cancel, 5) is None
