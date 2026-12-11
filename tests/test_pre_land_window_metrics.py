import time
from unittest.mock import Mock

import pytest

from dcp.cli.client import _LocalAppClient
from dcp.cli.main import _dispatch_command, build_parser
from dcp.core import ProjectSpec, StateDB, ValidationError
from dcp.core.db import PRE_LAND_ATTEMPT, PRE_LAND_QUEUE, PRE_LAND_REPORT
from dcp.server import ControlPlaneApp
from dcp.server.routers.acceptance import _worker_project_config, pre_land_config


API = "/v1/projects/demo/pre-land-reviews"


@pytest.fixture
def app(tmp_path):
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    app.projects.register(ProjectSpec.from_dict({"id": "demo"}))
    return app


@pytest.fixture
def history(app):
    now = time.time()
    put = app.db.kv_cas_put
    # The oldest visible reject is one second outside the default window.
    for index, (tid, age) in enumerate([
        ("single", 7201), ("single", 7200), ("C", 3600), ("C", 3599), ("A", 3598),
        ("A", 3597), ("B", 3596), ("B", 3595), ("B", 3594),
    ]):
        put("demo", PRE_LAND_REPORT, str(index), {
            "verdict": "reject", "task_id": tid, "recorded_at": now - age, "elapsed_s": index,
        })
    for key, age in [("old", 8000), ("recent", 600)]:
        put("demo", PRE_LAND_ATTEMPT, key, {"report": {
            "verdict": "error", "infra_reason": "timeout", "recorded_at": now - age,
        }})
    passed = {"verdict": "pass", "fingerprint": "passed", "recorded_at": now - 60}
    put("demo", PRE_LAND_REPORT, "passed", passed)
    put("demo", PRE_LAND_REPORT, "cache-alias", passed)
    put("demo", PRE_LAND_QUEUE, "completed", {
        "status": "completed", "created_at": now - 60, "report": passed,
    })
    return now


def test_window_counts_visible_reviews_across_pages(app, history):
    status = app._pre_land_status_dict("demo", limit=1, offset=2, now=history)
    assert len(status["reviews"]) == 1
    assert status["summary"] == {
        "total_reviews": 12, "verdict_counts": {"reject": 9, "error": 2, "pass": 1},
        "would_block_count": 0, "p50_elapsed_s": 4.0, "p95_elapsed_s": 7.6,
    }
    assert status["recent_window"] == {
        "window_hours": 2.0, "since": history - 7200, "total_reviews": 10,
        "verdict_counts": {"reject": 8, "error": 1, "pass": 1},
        "timeout_count": 1, "timeout_rate": 0.1, "p50_elapsed_s": 4.5,
        "multi_reject_tasks": [
            {"task_id": "B", "rejects": 3}, {"task_id": "A", "rejects": 2}, {"task_id": "C", "rejects": 2},
        ],
    }


def test_status_get_uses_requested_window(app, history):
    client = _LocalAppClient(app)
    status = client.request("GET", API + "?window_hours=0.5&limit=1&include_queue=false")
    assert "queue" not in status
    window = status["recent_window"]
    assert history - 1800 <= window.pop("since") <= time.time() - 1800
    assert window == {
        "window_hours": 0.5, "total_reviews": 2,
        "verdict_counts": {"error": 1, "pass": 1}, "timeout_count": 1, "timeout_rate": 0.5,
        "p50_elapsed_s": None, "multi_reject_tasks": [],
    }
    wider = client.request("GET", API + "?window_hours=720")
    assert wider["recent_window"]["total_reviews"] == 12
    assert wider["recent_window"]["timeout_rate"] == 0.1667
    assert wider["summary"] == status["summary"]


def test_empty_window_retains_history(app, history):
    window = app._pre_land_status_dict("demo", now=history + 7200)["recent_window"]
    assert window == {
        "window_hours": 2.0, "since": history, "total_reviews": 0, "verdict_counts": {},
        "timeout_count": 0, "timeout_rate": None, "p50_elapsed_s": None, "multi_reject_tasks": [],
    }


@pytest.mark.parametrize("invalid", ["", "two", "0", "-1", "nan", "inf", "-inf", "720.001"])
def test_invalid_window_returns_400(app, invalid):
    response = app.dispatch("GET", API, query={"window_hours": invalid})
    assert response.status == 400
    assert "window_hours" in response.body["message"]


def test_skip_ci_direct_done_worker_config():
    spec = ProjectSpec.from_dict({"id": "demo", "config": {"review": {"pre_land": {}}}})
    key = "allow_skip_ci_direct_done"
    cfg = spec.config["review"]["pre_land"]

    def worker_config():
        return _worker_project_config(spec, pre_land_config(spec))["review"]["pre_land"]

    assert worker_config().get(key, False) is False
    for value in (True, False, None):
        cfg[key] = value
        assert worker_config()[key] is value
    for invalid in (1, 0, "false"):
        cfg[key] = invalid
        with pytest.raises(ValidationError, match=key):
            pre_land_config(spec)


@pytest.mark.parametrize(("options", "query"), [
    ([], "?limit=50"), (["--window-hours", "0.5", "--limit", "3"], "?limit=3&window_hours=0.5"),
])
def test_cli_window_query(options, query):
    client = Mock()
    client.request.return_value = {}
    args = build_parser().parse_args(["acceptance", "pre-land-status", "--project", "demo", *options])
    assert _dispatch_command(args, client) == 0
    client.request.assert_called_once_with("GET", API + query)


@pytest.mark.parametrize("invalid", ["0", "-1", "nan", "inf", "721"])
def test_cli_rejects_invalid_window_before_request(invalid):
    client = Mock()
    args = build_parser().parse_args(["acceptance", "pre-land-status", "--project", "demo", "--window-hours", invalid])
    with pytest.raises(ValidationError, match="--window-hours"):
        _dispatch_command(args, client)
    client.request.assert_not_called()
