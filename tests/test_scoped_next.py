"""Scope must precede ranking, projected reservations and truncation in all transports."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Thread

import pytest

from dcp.cli.main import main
from dcp.core import ConflictError, TaskSpec
from dcp.server import create_http_server
from test_rework_arbitration_ui import _make_app


@pytest.fixture
def app(tmp_path):
    app = _make_app(tmp_path, config={"milestone_views": [
        {"id": "release", "anchor_tasks": ["ship"], "include_labels": ["extra"], "exclude_labels": ["later"]},
        {"id": "empty", "include_labels": ["unused"]},
    ]})
    for index in range(4):
        app.tasks.add_task("demo", TaskSpec(f"other-{index}", "Unrelated", priority=1,
            context={"rework_priority": True}, owned_paths=(f"src/{index}",)))
    for task in (
        TaskSpec("base", "Base", labels=("later", "env:linux"), owned_paths=("src/0",)),
        TaskSpec("mid", "Middle", depends_on=("base",)),
        TaskSpec("ship", "Ship", depends_on=("mid",)),
        TaskSpec("also", "Also", labels=("extra", "env:mac")),
        TaskSpec("omit", "Excluded", labels=("extra", "later")),
    ):
        app.tasks.add_task("demo", task)
    return app


def next_ids(app, **query):
    r = app.dispatch("GET", "/v1/projects/demo/tasks/next", query=query)
    assert r.status == 200, r.body
    return [t["task_id"] for t in r.body["tasks"]]


def test_scope_precedes_reservations_and_limit_but_never_bypasses_live_claim(app):
    assert next_ids(app, limit="1") == ["other-0"]
    assert next_ids(app, anchor="ship", limit="1") == ["base"]
    assert next_ids(app, milestone="release", limit="1") == ["base"]
    app.tasks.claim_task("demo", "other-0", owner_thread="existing", harness="human")
    assert next_ids(app, anchor="ship") == []
    assert next_ids(app, milestone="release") == ["also"]
    with pytest.raises(ConflictError):
        app.tasks.claim_task("demo", "base", owner_thread="late", harness="human")


def test_progress_scope_matches_adhoc_union_and_all_filters(app):
    progress = app.dispatch("GET", "/v1/projects/demo/progress").body
    view = progress["milestone_views"]["views"][0]
    expected = set(view["task_ids"]) & {t.task_id for t in app.tasks.list_tasks("demo", state="ready")}
    assert set(next_ids(app, milestone="release")) == expected == {"base", "also"}
    assert set(next_ids(app, anchor="ship", scope_label="extra", scope_exclude_label="later")) == expected
    assert next_ids(app, milestone="release", env="mac", label="extra") == ["also"]
    assert next_ids(app, milestone="release", exclude_env="linux", exclude_label="extra") == []
    assert next_ids(app, milestone="empty") == []
    app.tasks.mark_awaiting_acceptance("demo", "other-1")
    assert next_ids(app, milestone="release", max_awaiting_acceptance="1") == ["base"]


@pytest.mark.parametrize("query", [
    {"milestone": "absent"}, {"anchor": "ship,absent"}, {"milestone": "release", "anchor": "ship"},
    {"scope_exclude_label": "later"},
])
def test_invalid_scope_never_falls_back_to_global(app, query):
    assert app.dispatch("GET", "/v1/projects/demo/tasks/next", query=query).status == 400


def test_local_and_remote_cli_scope_parity(app, capsys):
    server = create_http_server(app, host="127.0.0.1", port=0)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for target in (["--db", str(app.db.path)], ["--core-url", f"http://127.0.0.1:{server.server_port}"]):
            for extra, expected in [
                (["--anchor", "ship", "--limit", "1"], ["base"]),
                (["--milestone", "empty"], []),
                (["--anchor", "ship", "--anchor", "also", "--exclude-env", "linux"], ["also"]),
                (["--scope-label", "extra", "--scope-exclude-label", "later"], ["also"]),
                (["--anchor", ""], []),
            ]:
                rc = main([*target, "task", "next", "--project", "demo", *extra])
                output = capsys.readouterr()
                assert rc == 0, output.err
                assert [t["task_id"] for t in json.loads(output.out)["tasks"]] == expected
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_parallel_claim_rechecks_ownership_even_after_matching_scope(app):
    def try_claim(owner):
        try:
            app.tasks.claim_task("demo", "base", owner_thread=owner, harness="human")
        except ConflictError:
            return False
        return True
    assert next_ids(app, anchor="ship") == ["base"]
    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(try_claim, ("one", "two"))) == 1
