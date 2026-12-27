"""CLI contract tests for `dcp operations cancel` and `dcp land --supersede` (CLI-355)."""

from __future__ import annotations

import io
import json
import os
import shlex
import urllib.error
from pathlib import Path

import pytest

from dcp.cli.client import _LocalAppClient, _LocalAppError
from dcp.cli.main import build_parser, main
from dcp.core import ProjectSpec, StateDB
from dcp.server import ControlPlaneApp, CoreHttpClient
from dcp.server import runner as runner_mod

SHA = "a" * 40


@pytest.fixture(autouse=True)
def _clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in list(os.environ):
        if key.startswith("DCP_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DCP_NO_AUTO_MIRROR_SYNC", "1")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _make_app(db_path: Path) -> ControlPlaneApp:
    app = ControlPlaneApp(StateDB(db_path))
    app.projects.register(
        ProjectSpec(
            project_id="demo",
            provider="local",
            host="localhost",
            repository_id="demo",
            repository_slug="org/demo",
            default_branch="main",
            adapter="generic.v1",
            config={},
        )
    )
    return app


def _wire_remote_to_app(
    app: ControlPlaneApp,
    monkeypatch: pytest.MonkeyPatch,
    *,
    expected_token: str | None = None,
) -> list[dict]:
    """Intercept CoreHttpClient urlopen calls and route them to an in-process ControlPlaneApp."""
    recorded: list[dict] = []

    def fake_urlopen(req, timeout=None):
        headers = {k.lower(): v for k, v in req.header_items()}
        if expected_token is not None:
            assert headers.get("authorization") == f"Bearer {expected_token}"
        raw = req.data or b""
        path = req.selector
        recorded.append(
            {
                "method": req.get_method(),
                "url": req.full_url,
                "path": path,
                "headers": headers,
                "body": json.loads(raw.decode("utf-8")) if raw else None,
                "timeout": timeout,
            }
        )
        resp = app.dispatch(req.get_method(), path, raw_body=raw, headers=headers)
        encoded = json.dumps(resp.body, ensure_ascii=False).encode("utf-8")
        if resp.status >= 400:
            raise urllib.error.HTTPError(
                req.full_url,
                resp.status,
                "error",
                hdrs={},
                fp=io.BytesIO(encoded),
            )

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self):
                return encoded

        return _Resp()

    monkeypatch.setattr(runner_mod.urllib.request, "urlopen", fake_urlopen)
    return recorded


@pytest.mark.parametrize("remote", [False, True])
def test_operations_cancel_queued_persists_provenance_and_returns_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    remote: bool,
) -> None:
    db = tmp_path / "state.sqlite3"
    app = _make_app(db)
    op_id = "land:task:T-1:111111111111"
    app.ops.submit(
        project_id="demo",
        operation_id=op_id,
        aggregate_key="task:T-1",
        kind="deliver",
        payload={"task_id": "T-1", "commit_sha": SHA},
        authority={"principal": "worker"},
    )

    if remote:
        monkeypatch.setenv("TEST_DCP_TOKEN", "secret-token-value")
        calls = _wire_remote_to_app(app, monkeypatch, expected_token="secret-token-value")
        target = ["--core-url", "http://core.test", "--token-env", "TEST_DCP_TOKEN"]
    else:
        calls = []
        target = ["--db", str(db)]

    rc = main(
        [
            *target,
            "operations",
            "cancel",
            "--operation",
            op_id,
            "--project",
            "demo",
            "--reason",
            "  superseded by newer commit  ",
        ]
    )
    out = capsys.readouterr()
    assert rc == 0, out.err
    assert out.err == ""
    receipt = json.loads(out.out)

    assert receipt["operation"]["operation_id"] == op_id
    assert receipt["operation"]["state"] == "cancelled"
    assert receipt["operation"]["authority"]["cancel_source"] == "user_stop"
    assert receipt["operation"]["authority"]["cancel_reason"] == "superseded by newer commit"
    assert receipt["cooperative"] is False
    assert "note" not in receipt

    follow_up = receipt["follow_up_command"]
    assert f"status --project demo --operation {op_id}" in follow_up
    parsed = build_parser().parse_args(shlex.split(follow_up)[1:])
    assert parsed.command == "status"
    assert parsed.project_id == "demo"
    assert parsed.operation == op_id

    stored = app.ops.get("demo", op_id)
    assert stored.state == "cancelled"
    assert stored.authority["cancel_source"] == "user_stop"
    assert stored.authority["cancel_reason"] == "superseded by newer commit"

    if remote:
        assert len(calls) == 1
        assert calls[0]["method"] == "POST"
        assert calls[0]["path"] == "/v1/projects/demo/operations/land%3Atask%3AT-1%3A111111111111/cancel"
        assert calls[0]["body"] == {
            "cancel_source": "user_stop",
            "cancel_reason": "superseded by newer commit",
        }


@pytest.mark.parametrize("remote", [False, True])
def test_operations_cancel_running_returns_cooperative_cancel_requested(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    remote: bool,
) -> None:
    db = tmp_path / "state.sqlite3"
    app = _make_app(db)
    op_id = "verify:pr:7:222222222222"
    app.ops.submit(
        project_id="demo",
        operation_id=op_id,
        aggregate_key="pr:7",
        kind="verify",
        payload={"commit_sha": SHA},
        authority={"principal": "worker"},
    )
    claimed = app.ops.claim_next(worker_id="worker-1", lease_seconds=60.0)
    assert claimed is not None and claimed.state == "running"

    if remote:
        _wire_remote_to_app(app, monkeypatch)
        target = ["--core-url", "http://core.test"]
    else:
        target = ["--db", str(db)]

    rc = main([*target, "operations", "cancel", "--operation", op_id, "--project", "demo", "--reason", "stop run"])
    out = capsys.readouterr()
    assert rc == 0, out.err
    assert out.err == ""
    receipt = json.loads(out.out)

    assert receipt["operation"]["state"] == "cancel_requested"
    assert receipt["operation"]["authority"]["cancel_source"] == "user_stop"
    assert receipt["operation"]["authority"]["cancel_reason"] == "stop run"
    assert receipt["cooperative"] is True
    assert "cooperatively" in receipt["note"]
    assert receipt["follow_up_command"] in receipt["note"]
    assert f"status --project demo --operation {op_id}" in receipt["follow_up_command"]

    stored = app.ops.get("demo", op_id)
    assert stored.state == "cancel_requested"
    assert stored.authority["cancel_source"] == "user_stop"
    assert stored.authority["cancel_reason"] == "stop run"


def test_operations_cancel_infers_project_and_strips_blank_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db = tmp_path / "state.sqlite3"
    app = _make_app(db)
    op_id = "op-inferred-1"
    app.ops.submit(
        project_id="demo",
        operation_id=op_id,
        aggregate_key="task:T-2",
        kind="verify",
        payload={},
        authority={},
    )
    (tmp_path / ".dcp.toml").write_text('project_id = "demo"\n', encoding="utf-8")
    calls = _wire_remote_to_app(app, monkeypatch)

    rc = main(["--core-url", "http://core.test", "operations", "cancel", "--operation", op_id, "--reason", "   "])
    out = capsys.readouterr()
    assert rc == 0, out.err
    receipt = json.loads(out.out)
    assert receipt["operation"]["state"] == "cancelled"
    assert calls[0]["body"] == {"cancel_source": "user_stop"}
    assert "cancel_reason" not in receipt["operation"]["authority"]


@pytest.mark.parametrize(
    "argv",
    [
        ["operations", "cancel", "--operation", "op-1", "--source", "maintenance"],
        ["operations", "cancel", "--operation", "op-1", "--force"],
        ["operations", "cancel", "--project", "demo"],
        ["op", "cancel", "--operation", "op-1"],
        ["cancel", "--operation", "op-1"],
    ],
)
def test_operations_cancel_rejects_disallowed_flags_and_aliases(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2
    out = capsys.readouterr()
    assert out.out == ""
    assert json.loads(out.err)["code"] == "usage_error"


def test_operations_cancel_rejects_blank_operation_id(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db = tmp_path / "state.sqlite3"
    _make_app(db)
    rc = main(["--db", str(db), "operations", "cancel", "--project", "demo", "--operation", "   "])
    out = capsys.readouterr()
    assert rc == 2
    assert out.out == ""
    assert json.loads(out.err)["code"] == "usage_error"


@pytest.mark.parametrize("remote", [False, True])
def test_operations_cancel_missing_operation_returns_nonzero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    remote: bool,
) -> None:
    db = tmp_path / "state.sqlite3"
    app = _make_app(db)
    if remote:
        _wire_remote_to_app(app, monkeypatch)
        target = ["--core-url", "http://core.test"]
    else:
        target = ["--db", str(db)]

    rc = main([*target, "operations", "cancel", "--operation", "does-not-exist", "--project", "demo"])
    out = capsys.readouterr()
    assert rc == 1
    assert out.out == ""
    err = json.loads(out.err)
    assert err["code"] == "not_found"
    assert err["http_status"] == 404


def test_land_supersede_forwards_supersede_operation_id_and_omits_when_unset(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sent_payloads: list[tuple[str, str, dict | None]] = []

    def fake_request(self, method: str, path: str, payload: dict | None = None, *, timeout=None):
        sent_payloads.append((method, path, payload))
        return {
            "created": True,
            "operation": {
                "operation_id": "land:task:T-1:aaaaaaaaaaaa",
                "project_id": "demo",
                "kind": "deliver",
                "state": "queued",
                "payload": {"commit_sha": SHA, "task_id": "T-1"},
            },
        }

    monkeypatch.setattr(CoreHttpClient, "request", fake_request)

    rc = main(
        [
            "--core-url",
            "http://core.test",
            "land",
            "--project",
            "demo",
            "--commit",
            SHA,
            "--task",
            "T-1",
            "--no-preflight",
            "--no-wait",
            "--supersede",
            "  land:task:T-1:old123  ",
        ]
    )
    out = capsys.readouterr()
    assert rc == 0, out.err
    assert len(sent_payloads) == 1
    method, path, payload = sent_payloads[0]
    assert (method, path) == ("POST", "/v1/projects/demo/land")
    assert payload is not None
    assert payload["supersede_operation_id"] == "land:task:T-1:old123"

    # Without --supersede (or with whitespace-only), supersede_operation_id is omitted.
    sent_payloads.clear()
    for extra in ([], ["--supersede", "   "]):
        rc = main(
            [
                "--core-url",
                "http://core.test",
                "land",
                "--project",
                "demo",
                "--commit",
                SHA,
                "--task",
                "T-1",
                "--no-preflight",
                "--no-wait",
                *extra,
            ]
        )
        out = capsys.readouterr()
        assert rc == 0, out.err
        assert "supersede_operation_id" not in sent_payloads[-1][2]


def test_land_supersede_forwards_payload_in_local_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from dcp.core import TaskSpec

    db = tmp_path / "state.sqlite3"
    app = _make_app(db)
    app.tasks.add_task("demo", TaskSpec(task_id="T-1", title="Supersede CLI e2e"))
    claimed = app.tasks.claim_task("demo", "T-1", owner_thread="thr-1", harness="human")
    claim_token = claimed.claim_token
    app.db.close()

    seen: list[tuple[str, str, dict | None]] = []
    orig_request = _LocalAppClient.request

    def spy_request(self, method: str, path: str, payload: dict | None = None):
        seen.append((method, path, payload))
        return orig_request(self, method, path, payload)

    monkeypatch.setattr(_LocalAppClient, "request", spy_request)

    # 1) Unbound land with --supersede forwards payload and fails closed (HTTP 409 -> exit 4).
    rc = main(
        [
            "--db", str(db), "land", "--project", "demo", "--commit", SHA,
            "--no-preflight", "--no-wait", "--supersede", "land:commit:old999",
        ]
    )
    out = capsys.readouterr()
    assert rc == 4, out.err
    assert seen[-1][0] == "POST" and seen[-1][1] == "/v1/projects/demo/land"
    assert seen[-1][2]["supersede_operation_id"] == "land:commit:old999"

    # 2) Task-linked end-to-end: submit commit A, hit 409 on commit B without --supersede, then succeed with --supersede.
    sha_b = "b" * 40
    rc_a = main(
        [
            "--db", str(db), "land", "--project", "demo", "--task", "T-1",
            "--claim-token", claim_token, "--commit", SHA, "--no-preflight", "--no-wait",
        ]
    )
    out_a = capsys.readouterr()
    assert rc_a == 0, out_a.err
    op_a = json.loads(out_a.out)["operation"]["operation_id"]

    rc_conflict = main(
        [
            "--db", str(db), "land", "--project", "demo", "--task", "T-1",
            "--claim-token", claim_token, "--commit", sha_b, "--no-preflight", "--no-wait",
        ]
    )
    out_conflict = capsys.readouterr()
    assert rc_conflict == 4
    err_payload = json.loads(out_conflict.err)
    assert op_a in (err_payload.get("next_action") or "")

    rc_b = main(
        [
            "--db", str(db), "land", "--project", "demo", "--task", "T-1",
            "--claim-token", claim_token, "--commit", sha_b, "--no-preflight", "--no-wait",
            "--supersede", op_a,
        ]
    )
    out_b = capsys.readouterr()
    assert rc_b == 0, out_b.err
    assert seen[-1][2]["supersede_operation_id"] == op_a
    receipt_b = json.loads(out_b.out)
    assert receipt_b["superseded_operation_id"] == op_a


@pytest.mark.parametrize("mode", ["http_top_level", "local_app_error", "http_detail_next_action"])
def test_land_409_active_delivery_exits_4_with_next_action_and_operation_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    expected_next = f"dcp land --project demo --commit {SHA} --task T-1 --supersede land:task:T-1:old123"
    if mode == "http_detail_next_action":
        error_body = {
            "error": "active_delivery",
            "message": "task 'T-1' already has an active delivery operation",
            "operation_id": "land:task:T-1:old123",
            "detail": {"next_action": expected_next},
        }
    else:
        error_body = {
            "error": "active_delivery",
            "message": "task 'T-1' already has an active delivery operation",
            "operation_id": "land:task:T-1:old123",
            "task_id": "T-1",
            "next_action": expected_next,
        }

    if mode == "local_app_error":
        db = tmp_path / "state.sqlite3"
        _make_app(db)

        def fail_local(self, method: str, path: str, payload: dict | None = None):
            raise _LocalAppError(409, error_body)

        monkeypatch.setattr(_LocalAppClient, "request", fail_local)
        target = ["--db", str(db)]
    else:
        encoded = json.dumps(error_body, ensure_ascii=False).encode("utf-8")

        def fail_http(req, timeout=None):
            raise urllib.error.HTTPError(
                req.full_url,
                409,
                "Conflict",
                hdrs={},
                fp=io.BytesIO(encoded),
            )

        monkeypatch.setattr(runner_mod.urllib.request, "urlopen", fail_http)
        target = ["--core-url", "http://core.test"]

    rc = main(
        [
            *target,
            "land",
            "--project",
            "demo",
            "--commit",
            SHA,
            "--task",
            "T-1",
            "--no-preflight",
            "--no-wait",
        ]
    )
    out = capsys.readouterr()
    assert rc == 4
    assert out.out == ""
    err = json.loads(out.err)
    assert err["code"] == "active_delivery"
    assert err["http_status"] == 409
    assert err["operation_id"] == "land:task:T-1:old123"
    assert err["next_action"] == expected_next


def test_guide_recovery_mentions_cancel_and_supersede_without_altering_land_command(
    tmp_path: Path,
) -> None:
    app = _make_app(tmp_path / "state.sqlite3")
    client = _LocalAppClient(app)
    for query in ("", "?compact=true"):
        guide = client.request("GET", f"/v1/projects/demo/guide{query}")
        assert "--supersede" not in guide["commands"]["land"]
        assert "dcp operations cancel --operation <OP_ID>" in guide["markdown"]
        assert "dcp land --supersede <OLD_OP_ID>" in guide["markdown"]
