"""The author path view is negotiated once and projected after author enrichment."""
import csv
from dataclasses import replace
import json
from pathlib import Path
import shlex
import threading

import pytest

from dcp.cli import main
from dcp.cli.client import _LocalAppClient
from dcp.cli.main import build_parser
from dcp.cli.workspace_guard import read_local_claim_state, register_local_mirror
from dcp.core.tasks.author_packet import read_author_packet
from dcp.harnesses import HarnessRegistry
from dcp.server import CoreHttpClient, create_http_server
from test_compound_domain_map import setup_repo, spec
from test_guide_worktree_ux import _init_bare_and_mirror
from test_shared_non_exclusive_paths_and_lean_context import add, claim, make_app


URL = "/v1/projects/demo/tasks/T-1/context"
INTERNAL = {"owned_paths", "delivery_scope", "reserved_paths", "active_other_leases",
            "claim_lease_until", "path_domains", "changed_files"}


def invoke(capsys, *args):
    assert main(list(args)) == 0
    return json.loads(capsys.readouterr().out)


def test_author_bytes_constant_under_100_other_claims(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    app = make_app(tmp_path)
    add(app.tasks, "T-1", "src/a.py", description="Current implementation only", acceptance=("Test `src/a.py`",))
    task = claim(app.tasks, "T-1")
    args = ("--db", str(app.db.path), "task", "context", "--project", "demo", "--id", "T-1")
    before = invoke(capsys, *args)["context"]
    for n in range(100):
        add(app.tasks, f"other-{n}", f"docs/{n}.md")
        claim(app.tasks, f"other-{n}")
    after = invoke(capsys, *args)["context"]
    assert before["paths"] == ["src/a.py"] and task.claim_token not in json.dumps(before)
    assert before["acceptance_criteria"] == list(task.acceptance)
    assert INTERNAL.isdisjoint(after) and "path_conflict" not in after
    assert json.dumps(before, sort_keys=True).encode() == json.dumps(after, sort_keys=True).encode()
    full = invoke(capsys, *args, "--full")["context"]
    raw = _LocalAppClient(app).request("GET", URL + "?view=author")["context"]
    assert len(raw["active_other_leases"]) == len(full["active_other_leases"]) == 100
    assert task.claim_token not in json.dumps(full) and raw["claim_token"] == task.claim_token
    assert raw["owned_paths"] == full["delivery_scope"] == full["reserved_paths"] == after["paths"]


def test_conflict_shows_only_actual_holder_with_quoted_release_command(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    app = make_app(tmp_path, {"tasks": {"shared_non_exclusive_paths": ["docs/common"]}})
    target = "docs/common/a,b 'note'.md"
    add(app.tasks, "T-1", "docs")
    add(app.tasks, "peer", target)
    add(app.tasks, "unrelated", "docs-archive")
    held = claim(app.tasks, "peer")
    claim(app.tasks, "unrelated")
    args = ("--db", str(app.db.path), "task", "context", "--project", "demo", "--id", "T-1")
    packet = invoke(capsys, *args)["context"]
    assert "unrelated" not in json.dumps(packet) and held.claim_token not in json.dumps(packet)
    conflict = packet["path_conflict"]
    assert (conflict["path"], conflict["held_path"], conflict["holder_task_id"]) == ("docs", target, "peer")
    assert conflict["reason"] == "path_lease_conflict"
    parsed = build_parser().parse_args(shlex.split(conflict["next_action"])[1:])
    assert (parsed.db, parsed.action, parsed.to_task, parsed.from_task) == (app.db.path, "request-release", "peer", "T-1")
    assert next(csv.reader([parsed.paths])) == [target]
    app.tasks.release_task_paths("demo", "peer", claim_token=held.claim_token, paths=[target])
    assert "path_conflict" not in invoke(capsys, *args)["context"]


def test_old_core_is_projected_in_one_request_without_changing_raw_packet(tmp_path):
    app = make_app(tmp_path)
    add(app.tasks, "T-1", "src/run.py")
    add(app.tasks, "other", "src")
    claim(app.tasks, "other")
    legacy = _LocalAppClient(app).request("GET", URL + "?view=author")
    calls = []

    def older_core(method, url):
        calls.append((method, url))
        return legacy

    view = read_author_packet(older_core, "demo", "T-1")
    assert calls == [("GET", URL + "?view=author&paths=lean&read_intent=preview")]
    assert view["paths"] == ["src/run.py"] and INTERNAL.isdisjoint(view)
    assert view["path_conflict"]["holder_task_id"] == "other"
    assert len(legacy["context"]["active_other_leases"]) == 1 and "paths" not in legacy["context"]


@pytest.mark.parametrize("legacy", [False, True])
def test_headless_receives_only_the_lean_context_even_for_an_empty_plan(tmp_path, legacy):
    app = make_app(tmp_path)
    add(app.tasks, "T-1", description="Investigate", acceptance=("Explain",))
    add(app.tasks, "other", "src/other")
    claim(app.tasks, "other")
    delivered = []
    client = _LocalAppClient(app)

    def request(method, url):
        return client.request(method, url.split("&")[0] if legacy else url)

    class Runner:
        def run(self, *, prompt, **kwargs):
            delivered.append(json.loads(prompt))
            return {"ok": True}

    registry = HarnessRegistry()
    registry.register(replace(registry.resolve("codex"), headless_run=Runner()))
    dispatch, = app.tasks.dispatch_ready("demo", registry=registry, request=request, max_concurrent=3)
    packet, = delivered
    assert packet["claim_token"] == dispatch["claim_token"]
    assert packet["description"] == "Investigate" and packet["paths"] == []
    assert INTERNAL.isdisjoint(packet) and "path_conflict" not in packet
    assert packet == read_author_packet(client.request, "demo", "T-1")


@pytest.mark.parametrize("holdout", [False, True])
def test_http_projection_preserves_mount_evidence_and_does_not_replay_telemetry(tmp_path, holdout):
    setup_repo(tmp_path)
    config = spec(tmp_path).config
    config["compound"]["holdout_pct"] = 50 if holdout else 0
    app = make_app(tmp_path, config)
    path = "app/api/run.py"
    add(app.tasks, "T-1", path, acceptance=(f"Run `{path}`",))
    claim(app.tasks, "T-1")
    server = create_http_server(app, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
    thread.start()
    try:
        client = CoreHttpClient(f"http://127.0.0.1:{server.server_port}")
        lean = client.request("GET", URL + "?view=author&paths=lean")["context"]
        first = app.db.kv_get("demo", "compound", "telemetry")
        old = client.request("GET", URL + "?view=author")["context"]
        full = client.request("GET", URL + "?view=author&paths=lean&full=true")["context"]
        assert first == app.db.kv_get("demo", "compound", "telemetry")
        assert first[1]["receipts"]["T-1"]["holdout"] is holdout
        assert lean["paths"] == [path] and INTERNAL.isdisjoint(lean)
        assert old["path_domains"] == full["path_domains"]
        assert lean["compound_mount"] == old["compound_mount"]
        assert lean["land_checklist"] == old["land_checklist"]
        assert lean.get("compound_lessons") == old.get("compound_lessons")
        if holdout:
            assert "compound_lessons" not in lean
        else:
            assert lean["compound_mount"]["cards"][0]["matched_paths"] == [path]
            assert lean["land_checklist"]["verification_plan"]["criteria"][0]["referenced_paths"] == [path]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_claim_worktree_uses_one_plan_and_retains_heartbeat_binding_and_ack(tmp_path, monkeypatch, capsys):
    _, mirror = _init_bare_and_mirror(tmp_path)
    monkeypatch.chdir(mirror)
    monkeypatch.setenv("HOME", str(tmp_path))
    registry = tmp_path / "mirrors.json"
    register_local_mirror("demo", mirror, registry_path=registry)
    app = make_app(tmp_path)
    add(app.tasks, "T-1", "README.md", labels=("provides:data@v1",))
    base = ("--db", str(app.db.path), "task")
    task = ("--project", "demo", "--id", "T-1")
    receipt = invoke(capsys, *base, "claim", *task, "--harness", "human", "--owner", "author",
                     "--worktree", "--worktree-dir", str(tmp_path / "trees"), "--mirrors-file", str(registry))
    monkeypatch.chdir(Path(receipt["worktree_path"]))
    assert receipt["context"]["paths"] == ["README.md"]
    assert INTERNAL.isdisjoint(receipt["context"]) and INTERNAL.isdisjoint(receipt["task"])
    assert receipt["context"]["interface_contracts"]["declarations"] == ["provides:data@v1"]
    token = read_local_claim_state()["claim_token"]
    assert token == app.tasks.get("demo", "T-1").claim_token and token not in json.dumps(receipt)
    app.tasks.update_task("demo", "T-1", title="Changed requirement", reason="Clarify")
    hb = invoke(capsys, *base, "heartbeat", *task)
    assert token not in json.dumps(hb)
    current = invoke(capsys, *base, "context", *task)["context"]
    assert hb["spec_changed"] and hb["spec_rev"] == current["spec_rev"]
    ack = invoke(capsys, *shlex.split(current["next_action"])[1:])
    assert ack["acked_spec_rev"] == read_local_claim_state()["acked_spec_rev"] == current["spec_rev"]


@pytest.mark.parametrize("remaining", [(), ("still-held",)])
def test_active_claim_does_not_request_back_an_intentional_release(tmp_path, remaining):
    app = make_app(tmp_path)
    add(app.tasks, "T-1", "handed-off", *remaining)
    task = claim(app.tasks, "T-1")
    app.tasks.release_task_paths("demo", "T-1", paths=["handed-off"], claim_token=task.claim_token)
    add(app.tasks, "peer", "handed-off")
    claim(app.tasks, "peer")
    client = _LocalAppClient(app)
    for legacy in (True, False):
        def request(method, url):
            return client.request(method, url.split("&")[0] if legacy else url)
        packet = read_author_packet(request, "demo", "T-1")
        assert packet["paths"] == ["handed-off", *remaining]
        assert "path_conflict" not in packet


def test_old_core_missing_reservations_uses_the_available_plan_only():
    packet = dict(project_id="demo", task_id="T-1", state="claimed", claim_token="token",
                  owned_paths=["src/a"], active_other_leases=[dict(path_prefix="src", task_id="T-2")])
    def read(*_):
        return {"context": packet}

    assert read_author_packet(read, "demo", "T-1")["path_conflict"]["holder_task_id"] == "T-2"
    del packet["owned_paths"]
    empty = read_author_packet(read, "demo", "T-1")
    assert empty["paths"] == [] and "path_conflict" not in empty


def test_strict_guide_does_not_claim_automatic_permissions(tmp_path):
    app = make_app(tmp_path, {"tasks": {"allow_new_sibling_splits": False, "allow_new_test_files": False}})
    guide = app.dispatch("GET", "/v1/projects/demo/guide").body["markdown"]
    assert "no new-file exceptions outside the declared paths" in guide
    assert "view=author&paths=lean" in guide


def test_operation_occupancy_is_inspected_instead_of_messaging_a_fake_task():
    from dcp.core.tasks.author_packet import release_args
    args = release_args({"project_id": "demo", "task_id": "T"},
                        {"holder_task_id": "operation:land:pr:35", "path": "src/shared"})
    assert args == ("status", "--project", "demo", "--operation", "land:pr:35")


def test_adaptive_parallel_lean_context_hides_ordinary_paths_and_keeps_authorized_ones(tmp_path):
    cfg = {
        "tasks": {
            "path_mode": "adaptive",
            "parallel_paths": True,
            "adaptive_paths": ["src", "tests"],
        },
        "protected_paths": ["src/protected"],
    }
    app = make_app(tmp_path, cfg)
    add(
        app.tasks,
        "T-1",
        "src/feature.py",
        "tests/unit/test_feature.py",
        "tests/conftest.py",
        "src/protected/catalog.json",
        "scripts/deploy.py",
    )
    add(app.tasks, "T-2", "src/only_ordinary.py", "tests/unit/test_only.py")
    client = _LocalAppClient(app)

    lean1 = read_author_packet(client.request, "demo", "T-1")
    full1 = read_author_packet(client.request, "demo", "T-1", full=True)
    assert lean1["paths"] == ["tests/conftest.py", "src/protected/catalog.json", "scripts/deploy.py"]
    assert full1["owned_paths"] == [
        "src/feature.py",
        "tests/unit/test_feature.py",
        "tests/conftest.py",
        "src/protected/catalog.json",
        "scripts/deploy.py",
    ]
    lean2 = read_author_packet(client.request, "demo", "T-2")
    assert lean2["paths"] == []


@pytest.mark.parametrize("mode,parallel", [
    ("legacy", False),
    ("strict", False),
    ("adaptive", False),
])
def test_non_parallel_or_non_adaptive_lean_context_retains_full_paths(tmp_path, mode, parallel):
    app = make_app(tmp_path, {"tasks": {"path_mode": mode, "parallel_paths": parallel}})
    add(app.tasks, "T-1", "src/feature.py", "scripts/deploy.py")
    client = _LocalAppClient(app)
    lean = read_author_packet(client.request, "demo", "T-1")
    assert lean["paths"] == ["src/feature.py", "scripts/deploy.py"]


def test_legacy_pre_parallel_claim_retains_paths_after_enabling_parallel_paths(tmp_path):
    app = make_app(tmp_path, {"tasks": {"path_mode": "adaptive", "parallel_paths": False}})
    add(app.tasks, "T-1", "src/common.py")
    claim(app.tasks, "T-1")
    spec_obj = app.projects.get("demo").spec
    app.projects.update_config(
        replace(spec_obj, config={"tasks": {"path_mode": "adaptive", "parallel_paths": True}})
    )
    client = _LocalAppClient(app)
    lean = read_author_packet(client.request, "demo", "T-1")
    assert lean["paths"] == ["src/common.py"]
