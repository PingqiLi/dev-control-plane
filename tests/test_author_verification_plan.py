"""Author plan is a read-only projection of the selected checks and both AC lists."""
import json
from urllib.parse import urlsplit, parse_qsl

from dcp.cli.main import main
from dcp.core import StateDB, TaskSpec, ProjectSpec
from dcp.core.tasks.author_packet import read_author_packet
from dcp.server import ControlPlaneApp


def make_app(tmp_path):
    app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    app.projects.register(ProjectSpec.from_dict({"project_id": "demo", "provider": "local",
        "config": {"verify": {"commands": [
            {"name": "unit", "cmd": ["true"], "paths": ["src/"]},
            {"name": "entry", "cmd": ["true"], "paths": ["bin/"]},
        ]}}}))
    return app


def read(app):
    def request(method, url):
        split = urlsplit(url)
        result = app.dispatch(method, split.path, query=dict(parse_qsl(split.query)))
        assert result.status == 200, result.body
        return result.body
    return read_author_packet(request, "demo", "T")["land_checklist"]["verification_plan"]


def test_first_claim_author_dispatch_and_cli(tmp_path, capsys):
    app = make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec("T", "Deploy in both environments",
        owned_paths=("src/helper.py", "bin/run"), acceptance=("Run `bin/run` in both environments", "Recover on error"),
        exploratory_acceptance=("Measure startup",)))
    before = app.tasks.claim_task("demo", "T", owner_thread="worker", harness="codex")
    plan = read(app)
    assert main(["--db", str(tmp_path / "state.db"), "task", "context", "--project", "demo", "--id", "T"]) == 0
    assert json.loads(capsys.readouterr().out)["context"]["land_checklist"]["verification_plan"] == plan
    assert app.tasks.get("demo", "T") == before
    entry, recover, explore = plan["criteria"]
    assert entry["referenced_paths"] == ["bin/run"] and entry["checks"] == ["entry"]
    assert not recover["checks"] and "entrypoint" in recover["missing"]
    assert explore["kind"] == "exploratory"
    assert all(row["evidence"] == "unknown" for row in plan["criteria"])
    assert set(plan["scenarios"]) == {"normal", "failure", "recovery"}


def test_plan_recomputes_without_inventing_coverage(tmp_path):
    app = make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec("T", "Launch", acceptance=("Run `bin/run`",), owned_paths=("src/helper.py",)))
    v1 = read(app)
    assert not v1["criteria"][0]["checks"]  # Unit tests for helper do not cover the CLI.
    app.tasks.update_task("demo", "T", owned_paths=["src/helper.py", "bin/run"], reason="real entry")
    v2 = read(app)
    assert v1["fingerprint"] != v2["fingerprint"]
    assert v1["criteria"][0]["id"] == v2["criteria"][0]["id"]
    assert v2["criteria"][0]["checks"] == ["entry"]
    app.tasks.update_task("demo", "T", exploratory_acceptance=["Investigate"], reason="scope")
    assert read(app)["contract_sha256"] != v2["contract_sha256"]


def test_legacy_empty_scope_and_unavailable_verification(tmp_path):
    app = make_app(tmp_path)
    app.tasks.add_task("demo", TaskSpec("T", "Legacy"))
    assert read(app)["criteria"] == []
    app.tasks.update_task("demo", "T", acceptance=["Run"], reason="need evidence")
    plan = read(app)
    assert "entrypoint" in plan["criteria"][0]["missing"]
    assert plan["advisory"] and "not_applicable" in plan["instructions"]


def test_no_plan_can_open_from_a_real_entry_without_getting_a_lease(tmp_path):
    from test_land_fencing import _init_bare_and_work, _push_branch_commit

    bare, work, base = _init_bare_and_work(tmp_path)
    first_sha = _push_branch_commit(work, base, "main", {"bin/run": "real"}, "deploy")
    app = make_app(tmp_path)
    spec = app.projects.get("demo").spec
    spec.config["verify"]["repo_path"] = str(bare)
    app.projects.update_config(spec)
    app.tasks.add_task("demo", TaskSpec("T", "Deploy",
                                      acceptance=("Use `./bin/run`", "Do not guess from `src/missing.py`")))
    original = app.tasks.claim_task("demo", "T", owner_thread="worker", harness="codex")
    plan = read(app)
    assert plan["basis"] == "opening_paths"
    assert plan["criteria"][0]["referenced_paths"] == ["bin/run"]
    assert plan["criteria"][0]["checks"] == ["entry"]
    assert plan["criteria"][0]["evidence"] == "unknown"
    assert plan["criteria"][1]["missing"] == ["entrypoint", "check"]
    packet = app.tasks.build_task_context("demo", "T", author_view=True)
    assert packet["land_checklist"]["path_evidence"]["base_sha"] == first_sha
    assert not packet["land_checklist"]["path_evidence"]["verified"]
    assert not packet["owned_paths"] and not packet["reserved_paths"]
    assert not app.tasks.active_leases("demo")
    _push_branch_commit(work, first_sha, "main", {"src/missing.py": "ready"}, "new baseline")
    second = read(app)
    assert second["criteria"][1]["checks"] == ["unit"]
    assert second["fingerprint"] != plan["fingerprint"]
    assert second["contract_sha256"] == plan["contract_sha256"]
    assert app.tasks.get("demo", "T") == original
