"""Isolated snapshots exercise the same reads used after a release."""
from datetime import UTC, datetime
from pathlib import Path
import json
import runpy
import subprocess

import pytest

from dcp.core import StateDB, TaskSpec
from dcp.core.projects import ProjectSpec
from dcp.server import ControlPlaneApp
from dcp.pipeline.compound import load_task_receipts
from test_compound_path_changes import ENTRY, ROUTE, SECOND, example, read, receipt

verify = runpy.run_path(str(Path(__file__).parents[1] / "scripts/compound_domain_smoke.py"))["verify"]


def test_project_isolation_ownership_and_budget(tmp_path):
    work = tmp_path / "work"
    folder = work / "docs/solutions"
    folder.mkdir(parents=True)
    (work / "api/shared").mkdir(parents=True)
    for name in ("order", "search"):
        (work / f"api/shared/{name}.py").write_text("def read(): pass\n")
    for name in ("one", "two"):
        (folder / f"{name}.md").write_text(
            f"---\nid: {name}\nstatus: active\nmechanism: missing {name}\ncheck: verify {name}\n"
            f"verified_at: {datetime.now(UTC).date()}\napplies_to_paths: [api/shared/]\n"
            "code_anchors: [api/shared/order.py:read]\n---\n")
    (work / ".dcp-domains.toml").write_text(
        'version=1\n[domains.orders]\npaths=["api/shared/order.py"]\n'
        '[domains.search]\npaths=["api/shared/search.py"]\n')
    def git(*args):
        subprocess.run(["git", "-C", str(work), *args], capture_output=True, check=True)
    git("init", "-q")
    git("add", ".")
    git("-c", "user.name=fixture", "-c", "user.email=test@example.org", "commit", "-qm", "demo")
    bare = tmp_path / "snapshot.git"
    git("clone", "--bare", ".", str(bare))
    (work / ".dcp-domains.toml").unlink()
    db = StateDB(tmp_path / "app.db")
    try:
        app = ControlPlaneApp(db)
        def get(route, **query):
            r = app.dispatch("GET", route, query=query)
            assert r.status == 200, r.body
            return r.body
        for pid, repo in (("old", work), ("mapped", bare)):
            app.projects.register(ProjectSpec.from_dict({
                "project": {"id": pid},
                "verify": {"repo_path": str(repo), "commands": [{"cmd": ["git", "status"]}]},
                "compound": {"enabled": True, "inject_author": True, "max_injected_cards": 1}}))
            app.tasks.add_task(pid, TaskSpec("T-1", "Demo", owned_paths=("api/shared/order.py",)))
        for pid in ("old", "mapped"):
            overview = get("/ui/api/compound/overview", active_pid=pid)
            path = f"/v1/projects/{pid}/compound/cards"
            good = get(path, paths="api/shared/order.py")
            result = verify(good, good, expected_domain="orders" if pid == "mapped" else None,
                            required=["one", "two"], overview=overview)
            assert len(result["main"]) == len(result["extra"]) == 1
            author = get(f"/v1/projects/{pid}/tasks/T-1/context", view="author")["context"]
            assert [lesson["id"] for lesson in author["compound_lessons"]] == result["main"]
            bad = get(path, paths="api/shared/search.py")
            assert bool(bad["match"]["lessons"]) == (pid == "old")
            with pytest.raises(ValueError, match="snapshots"):
                verify(good, bad)
            with pytest.raises(ValueError, match="matching"):
                verify(good, good, excluded=["one"])
    finally:
        db.close()


def test_empty_plan_cross_domain_deltas_follow_author_not_reservations(example):
    app, spec, task, _ = example
    spec.config["tasks"] = {"path_mode": "adaptive"}
    app.projects.update_config(spec)
    assert task.owned_paths == () and not app.tasks.active_leases("demo")
    opening = read(app, view="author", paths="lean")
    assert opening["paths"] == []
    assert [c["id"] for c in opening["compound_lessons"]] == ["demo"]
    initial = receipt(app.db)
    assert set(initial["exposures"]) == {"demo"}

    def report(rev, **fields):
        payload = dict(claim_token=task.claim_token, expected_owner_gen=task.context["owner_gen"],
                       expected_revision=rev, **fields)
        reply = app.dispatch("POST", ROUTE.removesuffix("context") + "path-observations",
                             raw_body=json.dumps(payload).encode())
        assert reply.status == 200, reply.body
        return reply.body

    passive = report(0, complete=True, paths=[ENTRY, SECOND], added_paths=[], present=False)
    assert passive["accepted"] and "compound_lessons" not in passive
    preview = read(app, view="candidate", files=json.dumps([SECOND]))
    assert {c["id"] for c in preview["compound_lessons"]} == {"alias", "web"}
    assert receipt(app.db) == initial

    delta = report(passive["revision"], present=True)
    assert [c["id"] for c in delta["compound_lessons"]] == ["web"]
    assert "compound_lessons" not in report(passive["revision"], present=True)
    after = receipt(app.db)
    assert after["exposures"]["demo"] == initial["exposures"]["demo"]
    assert after["exposures"]["web"]["presentation"]["verified"] is False
    assert after["exposures"]["web"]["presentation"]["source"] == "observation"
    assert app.tasks.get("demo", task.task_id).owned_paths == ()
    assert not app.tasks.active_leases("demo")
    assert load_task_receipts(app.db, "other", [task.task_id]) == {}
