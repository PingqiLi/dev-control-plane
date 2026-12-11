"""Effective policy parity through the registry, CLI, gate, and delivery worker."""

import json
import subprocess
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from dcp.cli.main import main
from dcp.core import ConflictError, ProjectSpec, StateDB, TaskSpec, ValidationError
from dcp.core.contracts import CheckCommand, RunSpec
from dcp.core.path_glob import matches_globs
from dcp.core.verify_policy import string_list
from dcp.core.tasks.models import is_shared_non_exclusive_path, resolve_shared_non_exclusive_paths
from dcp.core.tasks.path_scope import is_allowed_new_split_or_test_path, resolve_path_scope_policy
from dcp.pipeline.goal_catalog import load_project_goal_catalog
from dcp.plugins.generic import DeclarativeVerifyProvider
from dcp.plugins.python_monorepo import PythonMonorepoVerifyProvider
from dcp.plugins.strict_review import StrictSingleGenReviewGate
from dcp.providers.github import GitHubProvider
from dcp.server import ControlPlaneApp, WorkerPool
from dcp.server.pr_policy import record_review_observation, review_observation
from dcp.server.routers.acceptance import PreLandCI
from test_worker_pool import _init_bare_with_work, _push_feature

HEAD = "a" * 40
COMMAND = {"name": "typecheck", "cmd": ["tsc"], "paths": ["**/*.ts", "!vendor/"]}


def project(config, provider="local"):
    return ProjectSpec.from_dict({"project_id": "demo", "provider": provider, "config": config})


@pytest.mark.parametrize(("config", "field"), [
    ({"acceptance_review": {}, "review": {"post_land": {}}}, "acceptance_review has been unified under review.post_land"),
    ({"acceptance_rules": None}, "acceptance_rules has been unified under review.signoff"),
    ({"delivery": {"pre_land_review": {}}}, "delivery.pre_land_review has been unified under review.pre_land"),
    *(({"delivery": value}, "delivery section has been removed; use top-level delivery_mode and review.pre_land")
      for value in ({"pre_land": {"mode": "gated"}}, {"mode": "local_main"}, {}, None)),
    *(({"review": {old: {}, "typo": True}}, f"review.{old} has been unified under review.{new}")
      for old, new in (("pre_land_review", "pre_land"), ("acceptance_review", "post_land"), ("acceptance_rules", "signoff"))),
    ({"review": {"settlement_window_sec": 0}}, "review has unexpected fields: ['settlement_window_sec']"),
    ({"review": {"optional_review": "false"}}, "review.optional_review must be a boolean"),
    ({"review": {"settlement_seconds": 0}}, "review.settlement_seconds has been removed; use review.settlement_window_seconds"),
    ({"pytest_tmpfs_size": "1g"}, "pytest_tmpfs_size has been removed; use verify.tmpfs_size"),
    ({"verify": {"pytest_tmpfs_size": "2g", "tmpfs_size": "4g"}},
     "verify.pytest_tmpfs_size has been removed; use verify.tmpfs_size"),
    ({"verify": {"commands": [dict(COMMAND, pytest_tmpfs_size="2g")]}},
     "verify.commands[0].pytest_tmpfs_size has been removed; use verify.commands[0].tmpfs_size"),
    ({"verify": {"commands": [dict(COMMAND, services=[{"kind": "postgres", "pytest_tmpfs_size": "1g"}])]}},
     "verify.commands[0].services[0].pytest_tmpfs_size has been removed; use verify.commands[0].services[0].tmpfs_size"),
    *(({"verify": {key: {"fast": {"pytest_tmpfs_size": "2g"}}}},
       f"verify.{key}.fast.pytest_tmpfs_size has been removed; use verify.{key}.fast.tmpfs_size")
      for key in ("lane_resources", "full_lane_resources")),
    ({"verify": {"strategy": "python_monorepo", "tmpfs_size": "0g"}}, "verify.tmpfs_size must be positive"),
    *(({"verify": {"strategy": "python_monorepo", key: {"fast": {"tmpfs_size": "large"}}}},
       f"verify.{key}.fast.tmpfs_size must be a valid size specification")
      for key in ("lane_resources", "full_lane_resources")),
    ({"review": {"pre_land": []}}, "review.pre_land must be a mapping"),
    ({"review": {"post_land": []}}, "review.post_land must be a mapping"),
    ({"review": {"signoff": []}}, "review.signoff must be a mapping"),
    ({"review": {"signoff": {"human_signoff_labels": "ops"}}}, "review.signoff.human_signoff_labels"),
    ({"verify": {}}, "verify.commands"),
    ({"verify": {"executor": "docker_host", "skip_when_unmatched": True}}, "verify.commands"),
    ({"verify": {"strategy": "pyhton_monorepo", "commands": [COMMAND]}}, "verify.strategy"),
    ({"verify": {"commands": [COMMAND, COMMAND]}}, "verify.commands[1].name"),
    ({"verify": {"commands": [dict(COMMAND, cmd="tsc")]}}, "verify.commands[0].cmd"),
    ({"verify": {"commands": [dict(COMMAND, paths="*.ts")]}}, "verify.commands[0].paths"),
    ({"verify": {"commands": [dict(COMMAND, paths=["src/", 1])]}}, "verify.commands[0].paths[1]"),
    ({"review": {"pre_land": {"mode": "gaetd"}}}, "review.pre_land.mode"),
    ({"review": {"post_land": {"default_reviewers": ["missing"]}}}, "review.post_land.default_reviewers[0]"),
    ({"review": {"post_land": {"fallback_reviewers": ["missing"]}}}, "review.post_land.fallback_reviewers[0]"),
    ({"review": {"post_land": {"reviewers": {"bot": {"model": "m"}}}}}, "review.post_land.reviewers.bot.cli"),
    ({"review": {"post_land": {"reviewers": {"bot": {"harness": "codex"}}}}}, "review.post_land.reviewers.bot.model"),
    ({"review": {"post_land": {"reviewers": {"bot": {"cli": 42, "model": "m"}}}}}, "review.post_land.reviewers.bot.cli"),
    ({"review": {"post_land": {"reviewers": {"bot": {"cli": "codex", "model": " "}}}}}, "review.post_land.reviewers.bot.model"),
    ({"review": {"pre_land": {"custom_review_profiles": []}}},
     "review.pre_land.custom_review_profiles requires a mapping"),
    ({"protected_paths": "releases/"}, "protected_paths"),
])
def test_lint_register_and_update_reject_same_field(tmp_path, monkeypatch, capsys, config, field):
    _assert_manifest_rejected(tmp_path, monkeypatch, capsys, config, field, adapter="generic.v1")


def test_non_generic_adapter_rejects_unknown_review_mode(tmp_path, monkeypatch, capsys):
    _assert_manifest_rejected(tmp_path, monkeypatch, capsys, {"review": {"mode": "bogus"}},
                              "review.mode is unsupported", adapter="strict.v1")


def _assert_manifest_rejected(tmp_path, monkeypatch, capsys, config, field, *, adapter):
    monkeypatch.delenv("DCP_CONFIG", raising=False)
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"project_id": "demo", "adapter": adapter, "config": config}))
    assert main(["project", "lint", str(path), "--json"]) == 1
    error = json.loads(capsys.readouterr().err)["message"]
    assert field in error
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    spec = replace(project({}), adapter=adapter)
    invalid = replace(spec, config=config)
    for operation in (app.projects.register, app.projects.update_config):
        with pytest.raises(ValidationError) as exc:
            operation(invalid)
        assert str(exc.value) == error
        if operation == app.projects.register:
            app.projects.register(spec)
    assert app.projects.get("demo").spec.config == {}


@pytest.mark.parametrize(("provider", "config", "mode"), [
    ("local", {}, "local_main"),
    ("github", {"merge": {"local_only": True}}, "local_main"),
    ("github", {"delivery_mode": "local_main"}, "local_main"),
    ("github", {}, "github_pr"),
])
def test_delivery_mode_matches_guide_ui_and_execution(tmp_path, provider, config, mode):
    spec = project(config, provider)
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    app.projects.register(spec)
    guide = app.dispatch("GET", "/v1/projects/demo/guide")
    assert guide.body["delivery_mode"] == mode
    board = app.dispatch("GET", "/ui/projects/demo")
    assert f"模式：{mode}" in board.raw_bytes.decode()
    ci = PreLandCI.for_candidate(spec, {"commit_sha": HEAD, "pr_number": 7})
    assert ci.github_pr is (mode == "github_pr")


def test_minimal_registration_and_unmatched_plans_never_publish_passing_ci(tmp_path):
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    spec = project({})
    app.projects.register(spec)
    worker = WorkerPool(app)
    for index, (cfg, status, reason) in enumerate([
        ({}, "failed", "no_verify_commands_configured"),
        ({"verify": {"commands": [COMMAND]}}, "failed", "no_matching_commands_for_changed_files"),
        ({"verify": {"commands": [COMMAND], "skip_when_unmatched": True}}, "succeeded", "skip_when_unmatched"),
    ]):
        app.projects.update_config(replace(spec, config=cfg))
        op, _ = app.ops.submit(project_id="demo", operation_id=f"verify-{index}", aggregate_key="change",
                               kind="verify", payload={"commit_sha": HEAD, "changed_files": ["docs/readme.md"]},
                               authority={"principal": "tester"})
        assert worker.run_once(run_maintenance=False)
        done = app.ops.get("demo", op.operation_id)
        assert done.state == status
        if status == "succeeded":
            assert done.result["status"] == "skipped" and reason in done.result["reason"]
        else:
            assert reason in done.error
        assert app.verifier.latest_for_head("demo", "change", HEAD) is None
    gha = project({"verify": {"executor": "github_actions"}})
    assert not DeclarativeVerifyProvider().build_run_spec(gha, aggregate_key="change", commit_sha=HEAD, changed_files=()).commands


def test_duplicate_command_contract_and_monorepo_overlay():
    cmd = CheckCommand(name="unit", argv=("pytest",))
    with pytest.raises(ValidationError, match="duplicate"):
        RunSpec("demo", "change", HEAD, "docker_host", (cmd, cmd))
    cfg = {"strategy": "python_monorepo", "commands": [COMMAND]}
    provider = DeclarativeVerifyProvider()
    def build(config, files):
        return provider.build_run_spec(project({"verify": config}), aggregate_key="change",
                                       commit_sha=HEAD, changed_files=tuple(files))
    mixed = build(cfg, [".github/workflows/ci.yml", "index.ts"])
    assert len(mixed.commands) > 1 and mixed.commands[-1].name == "typecheck"
    nested = build(cfg, [".github/workflows/ci.yml", "a/b/index.ts", "vendor/lib.ts"])
    assert nested.commands[-1].name == "typecheck"
    assert "typecheck" not in [c.name for c in build(cfg, [".github/workflows/ci.yml", "vendor/lib.ts"]).commands]
    with pytest.raises(ValidationError, match="duplicate"):
        build({**cfg, "commands": [dict(COMMAND, name=mixed.commands[0].name)]}, [".github/workflows/ci.yml", "index.ts"])


def test_effective_diff_and_explain_through_cli(tmp_path, capsys):
    path = tmp_path / "manifest.json"
    cli = ["--db", str(tmp_path / "db"), "project"]
    config = {"verify": {"commands": [COMMAND, {"name": "lint", "cmd": ["lint"]}]},
              "protected_paths": ["src/private"], "merge": {"serialized_path_prefixes": ["src/private"]},
              "review": {"pre_land": {"mode": "gated", "profile_routing_rules": [
                  {"profile": "code_strict", "match_labels": ["public"], "match_globs": COMMAND["paths"]}
              ]}}}
    path.write_text(json.dumps(project(config).to_dict()))
    assert main([*cli, "register", str(path)]) == 0
    capsys.readouterr()
    for changed in ("index.ts", "a/b/index.ts", "src/private/app.ts", "vendor/lib.ts"):
        assert main([*cli, "explain", "--project", "demo", "--files", changed, "--label", "public", "extra"]) == 0
        out = json.loads(capsys.readouterr().out)
        ts = changed != "vendor/lib.ts"
        assert ("typecheck" in [c["name"] for c in out["verify"]["commands"]]) == ts
        assert isinstance(out["review"]["pre_land"]["reason"], dict) == ts
        assert bool(out["protected_paths"]) == out["merge"]["serialized"] == changed.startswith("src/private/")
    config["verify"]["commands"] = [dict(COMMAND, cmd=["typecheck"])]
    config["delivery_mode"] = "local_main"
    config["merge"]["local_only"] = True
    path.write_text(json.dumps(project(config).to_dict()))
    assert main([*cli, "diff", str(path)]) == 0
    changes = json.loads(capsys.readouterr().out)["changes"]
    assert {"added", "removed", "modified"} == {c["change"] for c in changes}
    assert any(c.get("before", {}) == {"name": "lint", "cmd": ["lint"]} for c in changes)
    assert not any(c["path"] == "config.delivery_mode" for c in changes)


def test_all_protected_sources_are_exclusive_and_block_auto_allow():
    cfg = {"protected_paths": ["tests/signing"], "merge": {"migration_prefixes": ["tests/schema"]},
           "goal_catalog": {"repo_relpath": "tests/test_catalog.py"},
           "tasks": {"shared_non_exclusive_paths": ["tests"]}}
    scope = resolve_path_scope_policy(cfg)
    shared, protected = resolve_shared_non_exclusive_paths(cfg)
    assert protected == scope.protected_paths
    for path in ("tests/signing/test_key.py", "tests/schema/test_db.py", "tests/test_catalog.py"):
        assert not is_shared_non_exclusive_path(path, shared_patterns=shared, protected_paths=protected)
        assert not is_allowed_new_split_or_test_path(path, ["src/app.py"], policy=scope)


def test_configured_catalog_fails_closed_on_dependency_removal(tmp_path):
    bare, _, _ = _init_bare_with_work(tmp_path)
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    app.projects.register(project({}))
    app.tasks.add_task("demo", TaskSpec("A", "dependency"))
    app.tasks.add_task("demo", TaskSpec("B", "consumer", depends_on=("A",)))
    assert load_project_goal_catalog(project({})) is None
    for catalog, field in [
        ({}, "repo_relpath"),
        ({"file_path": str(tmp_path / "missing")}, "file_path"),
        ({"repo_relpath": "catalog.json"}, "repo_path"),
        ({"repo_path": str(bare), "repo_relpath": "catalog.json", "ref": "missing"}, "missing"),
        ({"repo_path": str(bare), "repo_relpath": "missing.json"}, "missing.json"),
        ({"inline": []}, "inline"),
    ]:
        app.projects.update_config(project({"goal_catalog": catalog}))
        with pytest.raises(ValidationError, match=field):
            load_project_goal_catalog(app.projects.get("demo").spec)
        response = app.dispatch("PATCH", "/v1/projects/demo/tasks/B", raw_body=json.dumps({
            "depends_on": [], "reason": "remove dependency",
        }).encode())
        assert response.status == 400 and field in response.body["message"]
        assert app.tasks.get("demo", "B").depends_on == ("A",)


def test_strict_review_observations_settle_and_block_through_gate(tmp_path, monkeypatch):
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    spec = project({"review": {"mode": "strict_single_gen", "settlement_window_seconds": 60}}, "github")
    app.projects.register(spec)
    snapshot = SimpleNamespace(head_sha=HEAD, changed_files=[], reviews=[], review_threads=[], complete=True)
    monkeypatch.setattr(app.github, "fetch_pr_snapshot", lambda *a: snapshot)
    def observe(n):
        app.ops.submit(project_id="demo", operation_id=f"observe-{n}", aggregate_key="pr:7", kind="observe_pr",
                       payload={"pr": 7}, authority={"principal": "collector"})
        assert WorkerPool(app).run_once(run_maintenance=False)
        response = app.dispatch("POST", "/v1/projects/demo/gate", raw_body=json.dumps({
            "aggregate_key": "pr:7", "commit_sha": HEAD,
        }).encode())
        return response.body["decision"]["review"]
    assert observe(1)["status"] == "waiting"
    row = {"id": "review-1", "state": "APPROVED", "commit": {"oid": HEAD}, "author": {"login": "reviewer"},
           "submittedAt": datetime.now(timezone.utc).isoformat()}
    snapshot.reviews = [row]
    assert observe(2)["reason"] == "review_settlement_window"
    row["submittedAt"] = "2020-01-01T00:00:00Z"
    assert observe(3)["status"] == "approved"
    snapshot.review_threads = [{"id": "thread-1", "isResolved": False, "path": "file.ts"}]
    assert observe(4)["status"] == "blocked"
    snapshot.review_threads[0]["isResolved"] = True
    assert observe(5)["status"] == "approved"
    snapshot.reviews.append(dict(row, id="review-2"))
    assert observe(6)["reason"] == "duplicate_review_generation_detected"


def test_pr_validates_projected_tree_before_merge_even_without_task(tmp_path, monkeypatch):
    bare, work, base = _init_bare_with_work(tmp_path)
    head = _push_feature(work, base, "feature", {"new.txt": "candidate"}, "feature")
    live = _push_feature(work, base, "main", {"other.txt": "concurrent"}, "advance target")
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    spec = project({"verify": {"repo_path": str(bare), "commands": [{"cmd": ["git", "diff", "--check"]}]},
                    "merge": {"allow_authorized_skip_ci": True}}, "github")
    generic = app.plugins.get(spec.adapter)
    seen = []
    class Policy(type(generic.merge)):
        def validate_merged_commit(self, spec, *, merged_commit_sha, changed_files):
            seen.append((merged_commit_sha, changed_files))
            assert subprocess.check_output(["git", "-C", bare, "show", f"{merged_commit_sha}:other.txt"]) == b"concurrent"
            raise ConflictError("candidate rejected")
    app.plugins.register(replace(generic, name="candidate.v1", merge=Policy()))
    app.projects.register(replace(spec, adapter="candidate.v1"))
    snap = SimpleNamespace(base_branch="main", base_sha=live, head_sha=head, merged=False)
    monkeypatch.setattr(app.github, "fetch_pr_snapshot", lambda *a: snap)
    monkeypatch.setattr(app.github, "merge_pr_exact_sha", lambda *a, **kw: pytest.fail("rejected candidate reached PUT"))
    queued = app.dispatch("POST", "/v1/projects/demo/land", raw_body=json.dumps({
        "pr_number": 7, "commit_sha": head, "skip_ci_reason": "policy test",
    }).encode())
    assert queued.status == 202, queued.body
    assert WorkerPool(app).run_once(run_maintenance=False)
    done = app.ops.get("demo", queued.body["operation"]["operation_id"])
    assert done.state == "failed" and "candidate rejected" in done.error
    assert len(seen) == 1 and seen[0][0] != head and seen[0][1] == ("new.txt",)


def test_workspace_member_mirrors_follow_configured_root(tmp_path):
    bare, work, base = _init_bare_with_work(tmp_path)
    changed = "modules/billing/src/billing/ledger.py"
    local_test = "modules/billing/tests/test_ledger.py"
    unrelated = "modules/shipping/tests/billing/test_ledger.py"
    imported = "modules/shipping/tests/test_consumer.py"
    head = _push_feature(work, base, "members", {
        changed: "total = 0", local_test: "def test_ledger(): pass",
        unrelated: "def test_ledger(): pass", imported: "from billing.ledger import total",
    }, "add workspace members")
    cfg = {"strategy": "python_monorepo", "repo_path": str(bare), "workspace_roots": ["modules"]}
    run = DeclarativeVerifyProvider().build_run_spec(project({"verify": cfg}), aggregate_key="members",
                                                    commit_sha=head, changed_files=(changed,))
    fast = next(c for c in run.commands if c.name == "fast")
    assert local_test in fast.argv and imported in fast.argv and unrelated not in fast.argv


def test_catalog_decode_error_names_source(tmp_path):
    path = tmp_path / "goals.json"
    path.write_text("{")
    with pytest.raises(ValidationError, match="goals.json"):
        load_project_goal_catalog(project({"goal_catalog": {"file_path": str(path)}}))
    path.write_text('{"groups":[{"id":"g","nodes":"invalid"}]}')
    with pytest.raises(ValidationError, match=r"groups\[0\].nodes"):
        load_project_goal_catalog(project({"goal_catalog": {"file_path": str(path)}}))


def test_pr_tree_confirmation_uses_exact_remote_object():
    from dcp.server.pr_policy import confirm_pr_candidate

    tree = "b" * 40
    spec = project({}, "github")
    calls = []
    def lookup(argv):
        calls.append(argv)
        return {"sha": HEAD, "tree": {"sha": tree}}
    github = SimpleNamespace(gh_exec=lookup)
    confirm_pr_candidate(github, spec, HEAD, tree)
    assert calls == [["api", f"repos/{spec.repository_slug}/git/commits/{HEAD}"]]
    with pytest.raises(ConflictError):
        confirm_pr_candidate(github, spec, HEAD, "c" * 40)


def test_flat_and_table_manifests_resolve_policy_fields():
    with pytest.raises(ValidationError, match="verify.strategy"):
        ProjectSpec.from_dict({"project_id": "flat", "verify": {"strategy": "misspelled"}})
    table = ProjectSpec.from_dict({"project": {"id": "table", "provider": "github", "delivery_mode": "local_main"}})
    assert not PreLandCI.for_candidate(table, {"commit_sha": HEAD}).github_pr
    with pytest.raises(ValidationError, match="duplicate policy field verify"):
        ProjectSpec.from_dict({"project_id": "flat", "config": {"verify": {}}, "verify": {"commands": [COMMAND]}})


@pytest.mark.parametrize("skip", [False, True])
def test_pull_runner_settles_empty_plan_without_executing(tmp_path, skip):
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    cfg = {"verify": {"commands": [COMMAND], "skip_when_unmatched": True}} if skip else {}
    app.projects.register(project(cfg))
    op, _ = app.ops.submit(project_id="demo", operation_id="plan", aggregate_key="change", kind="verify",
                           payload={"commit_sha": HEAD, "changed_files": ["README.md"]}, authority={"principal": "test"})
    response = app.dispatch("POST", "/v1/runners/claim", raw_body=b'{"runner_id":"worker","project_id":"demo"}')
    assert response.body == {"work": None, "settled": op.operation_id}
    done = app.ops.get("demo", op.operation_id)
    assert done.state == ("succeeded" if skip else "failed")
    assert done.result["status"] == ("skipped" if skip else "failed")
    assert app.verifier.latest_for_head("demo", "change", HEAD) is None


def _pr_review(rid, state, *, head=HEAD, author="reviewer", body=""):
    return {"id": rid, "state": state, "author": {"login": author}, "body": body,
            "commit": {"oid": head}, "submittedAt": "2020-01-01T00:00:00Z"}


def test_github_commented_generation_uses_review_body_and_pr_author():
    pr = {
        "author": {"login": "Owner"}, "headRefOid": HEAD, "baseRefOid": "b" * 40,
        "reviews": {"nodes": [
            _pr_review("initial", "COMMENTED", body="Checked the implementation"),
            _pr_review("owner", "COMMENTED", author="owner", body="Fixed"),
            _pr_review("reply", "COMMENTED", body="  "),
        ]},
        "reviewThreads": {"nodes": [{"id": "thread", "isResolved": False, "comments": {"nodes": [
            {"body": "P1 missing check"}, {"body": "Fixed"}, {"body": "Confirmed"},
        ]}}]},
    }
    def gh_exec(argv):
        if argv[1] == "graphql":
            query = next(arg for arg in argv if arg.startswith("query="))
            assert "author { login }" in query.split("pullRequest(number: $number) {")[1].split("reviews(")[0]
            fields = query.split("reviews(last: 50)")[1].split("comments(last:")[0]
            assert "body" in fields and "author { login }" in fields
            return {"data": {"repository": {"pullRequest": pr}}}
        return []

    spec = project({}, "github")
    github = GitHubProvider(gh_exec=gh_exec)
    for resolved in (False, True):
        pr["reviewThreads"]["nodes"][0]["isResolved"] = resolved
        observed = review_observation(github.fetch_pr_snapshot(spec, 7))
        assert [g["id"] for g in observed["generations"]] == ["initial"]
        verdict = StrictSingleGenReviewGate().evaluate(spec, aggregate_key="pr:7", head_sha=HEAD,
                                                       review_input=observed, now=2_000_000_000)
        assert verdict.reason == ("single_generation_settled_clean" if resolved else "unresolved_blocking_findings")


def test_observation_retains_only_head_scoped_authorizations_and_checks_latest_ancestor(tmp_path):
    bare, work, base = _init_bare_with_work(tmp_path)
    head = _push_feature(work, base, "repair", {"fixed": "yes"}, "repair")
    other = _push_feature(work, base, "other", {"unrelated": "yes"}, "other")
    spec = project({"verify": {"repo_path": str(bare), "commands": [COMMAND]}}, "github")
    db = StateDB(tmp_path / "db")
    ControlPlaneApp(db).projects.register(spec)
    key = ("demo", "review_observations", f"pr:7:{head}")
    authorized = {"duplicate_released": True, "waiver": {"head_sha": head, "authorized": True},
                  "skip_review_requested": True}
    db.kv_cas_put(*key, {**authorized, "approvals": 42, "observation_incomplete": True})
    rows = [_pr_review("first", "APPROVED", head=other), _pr_review("last", "APPROVED", head=base)]
    snap = SimpleNamespace(reviews=rows, head_sha=head, review_threads=[], complete=True)
    for ancestor in (True, False):
        observed = record_review_observation(db, spec, 7, snap)
        assert observed == db.kv_get(*key)[1]
        assert {k: observed[k] for k in authorized} == authorized
        assert not observed["observation_incomplete"] and observed["approvals"] == 0
        assert observed["descendant_of_reviewed_head"] is ancestor
        verdict = StrictSingleGenReviewGate().evaluate(spec, aggregate_key="pr:7", head_sha=head,
                                                       review_input=observed, now=2_000_000_000)
        assert verdict.status == ("approved" if ancestor else "blocked")
        rows.reverse()
    missing_repo = record_review_observation(db, project({}, "github"), 7, snap)
    assert missing_repo["observation_incomplete"] and "descendant_of_reviewed_head" not in missing_repo
    other_head = record_review_observation(db, spec, 7, SimpleNamespace(**{**vars(snap), "head_sha": base}))
    assert authorized.keys().isdisjoint(other_head)


@pytest.mark.parametrize(("mode", "live_state", "reason"), [
    ("strict", "DISMISSED", "review_generation_dismissed"),
    ("github_approval", "DISMISSED", "awaiting_approvals"),
    ("github_approval", "CHANGES_REQUESTED", "unresolved_review_findings"),
])
def test_merge_rechecks_observed_approval_and_explains_effective_mode(tmp_path, monkeypatch, mode, live_state, reason):
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    spec = project({"merge": {"allow_authorized_skip_ci": True}}, "github")
    if mode == "strict":
        plugin = replace(app.plugins.get(spec.adapter), name="strict.v1", review=StrictSingleGenReviewGate())
        app.plugins.register(plugin)
        spec = replace(spec, adapter=plugin.name)
    else:
        spec = replace(spec, config={**spec.config, "review": {"mode": mode}})
    app.projects.register(spec)
    explain = app.dispatch("GET", "/v1/projects/demo/guide", query={"files": '["src/a.py"]'})
    assert explain.body["review"]["mode"] == mode
    reviews = [_pr_review("initial", "APPROVED")]
    snap = SimpleNamespace(base_branch="main", base_sha="b" * 40, head_sha=HEAD, merged=False,
                           changed_files=[], reviews=reviews, review_threads=[], complete=True)
    monkeypatch.setattr(app.github, "fetch_pr_snapshot", lambda *a: snap)
    monkeypatch.setattr(app.github, "merge_pr_exact_sha", lambda *a, **kw: pytest.fail("revoked approval reached PUT"))
    worker = WorkerPool(app)
    app.ops.submit(project_id="demo", operation_id="observe", aggregate_key="pr:7", kind="observe_pr",
                   payload={"pr": 7}, authority={"principal": "collector"})
    assert worker.run_once(run_maintenance=False)
    queued = app.dispatch("POST", "/v1/projects/demo/land", raw_body=json.dumps({
        "pr_number": 7, "commit_sha": HEAD, "skip_ci_reason": "review gate test",
    }).encode())
    assert queued.status == 202, queued.body
    if live_state == "DISMISSED":
        reviews[0]["state"] = live_state
    else:
        reviews.append(_pr_review("new", live_state, author="second-reviewer"))
    assert worker.run_once(run_maintenance=False)
    done = app.ops.get("demo", queued.body["operation"]["operation_id"])
    assert done.state == "failed" and f"live PR review: {reason}" in done.error


@pytest.mark.parametrize("skip", [True, False])
def test_pull_runner_monorepo_default_executor_settles_plan(tmp_path, skip):
    bare, _, base = _init_bare_with_work(tmp_path)
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    plugin = replace(app.plugins.get("generic.v1"), name="mono.v1", verify=PythonMonorepoVerifyProvider())
    app.plugins.register(plugin)
    app.projects.register(replace(project({}), adapter=plugin.name, config={
        "verify": {"repo_path": str(bare), "skip_when_unmatched": skip},
    }))
    op, _ = app.ops.submit(project_id="demo", operation_id="plan", aggregate_key="change", kind="verify",
                           payload={"commit_sha": base, "changed_files": ["README.md"]}, authority={"principal": "test"})
    def claim(executor):
        return app.dispatch("POST", "/v1/runners/claim", raw_body=json.dumps({
            "supported_executors": [executor], "project_id": "demo",
        }).encode()).body
    assert claim("local_sandbox") == {"work": None}
    assert app.ops.get("demo", op.operation_id).state == "queued"
    assert claim("docker_host") == {"work": None, "settled": op.operation_id}
    done = app.ops.get("demo", op.operation_id)
    assert done.state == ("succeeded" if skip else "failed")
    assert done.result["status"] == ("skipped" if skip else "failed")
    assert "no_matching_commands_for_changed_files" in done.result["reason"]


def test_glob_normalization_and_empty_paths():
    for pattern in ("./src/**", "src//a.py", "src/"):
        assert matches_globs("src/a.py", [pattern])
        assert matches_globs("./src//a.py/", [pattern])
    for pattern in ("*", "**", "!vendor/**"):
        assert not matches_globs("", [pattern])
    assert not matches_globs("src/a.py", [""])
    assert not matches_globs("src/a.py", ["**", "!./src//"])
    assert string_list(["./src/**", "src//a.py", "!./vendor//"], "paths", paths=True) == [
        "src/**", "src/a.py", "!vendor",
    ]


def test_pre_land_live_base_uses_local_branch_for_github_local_main(tmp_path):
    bare, _, base = _init_bare_with_work(tmp_path)
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    spec = project({"delivery_mode": "local_main", "verify": {"repo_path": str(bare), "commands": [COMMAND]}}, "github")
    assert app._pre_land_live_base(spec, {"target_branch": "main"}, {}) == base


def test_review_policy_across_project_and_reviewer_entry_points(tmp_path, capsys):
    from dcp.cli.compound import _resolve_profile
    from dcp.executors.reviewer_harnesses import get_reviewer_harness_registry
    from dcp.server.routers.acceptance import _worker_project_config, pre_land_config
    from dcp.server.ui.details import is_pre_land_review_enabled

    review = {
        "mode": "strict_single_gen", "settlement_window_seconds": 7, "blocking_severities": ["P0"],
        "pre_land": {"mode": "gated", "executor": "remote_pull"},
        "post_land": {
            "enabled": False, "default_reviewers": ["audit"], "fallback_reviewers": ["gemini_neon_high"],
            "reviewers": {"audit": {"cli": "codex", "model": "custom-model"}},
            "author_model_review_prompts": {"custom-model": "Check the ledger."},
        },
        "signoff": {"human_signoff_paths": ["ledger/"]},
    }
    manifest = tmp_path / "project.json"
    manifest.write_text(json.dumps({"id": "demo", "review": review, "verify": {"commands": [COMMAND]}}))
    db = tmp_path / "state.db"
    cli = ["--db", str(db), "project"]
    assert main([*cli, "lint", str(manifest)]) == 0
    assert main([*cli, "register", str(manifest)]) == 0
    capsys.readouterr()
    signoff = {"human_signoff_labels": ["accounting"], "human_signoff_paths": ["ledger/"],
               "auto_accept_when_goal_awarded": False}
    assert main([*cli, "update", "--project", "demo", "--review-signoff-json", json.dumps(signoff)]) == 0
    capsys.readouterr()
    app = ControlPlaneApp(StateDB(db))
    spec = app.projects.get("demo").spec
    assert is_pre_land_review_enabled(spec.config)
    assert spec.config["review"]["signoff"] == signoff
    assert spec.config["review"]["pre_land"] == review["pre_land"]
    assert spec.config["review"]["post_land"] == review["post_land"]

    assert main([*cli, "explain", "--project", "demo", "--files", "src/a.ts"]) == 0
    explained = json.loads(capsys.readouterr().out)["review"]
    guide = app.dispatch("GET", "/v1/projects/demo/guide").body
    assert "human_signoff_paths: `ledger/`" in guide["markdown"]
    assert "auto_accept_when_goal_awarded=`False`" in guide["markdown"]
    for summary in (guide["review"], explained):
        assert (summary["mode"], summary["settlement_window_seconds"], summary["blocking_severities"]) == (
            "strict_single_gen", 7, ["P0"])
        assert summary["pre_land"]["mode"] == "gated"
        assert summary["post_land"]["default_reviewers"] == ["audit"]
        assert summary["signoff"]["human_signoff_labels"] == ["accounting"]

    forwarded = _worker_project_config(spec, pre_land_config(spec))["review"]
    assert forwarded["pre_land"]["executor"] == "remote_pull"
    assert forwarded["post_land"] == review["post_land"]
    assert forwarded["signoff"]["human_signoff_labels"] == ["accounting"]
    status = app.dispatch("GET", "/v1/projects/demo/acceptance/batch-status").body
    assert status["review"]["post_land"]["author_model_review_prompts"]["custom-model"] == "Check the ledger."
    assert not status["trigger"]["should_trigger"] and "review.post_land.enabled" in status["trigger"]["reason"]
    registry = get_reviewer_harness_registry()
    assert _resolve_profile(spec.config, None, registry).model == "custom-model"


def test_check_command_rejects_removed_tmpfs_key_on_deserialization():
    with pytest.raises(ValidationError, match="command.pytest_tmpfs_size has been removed; use command.tmpfs_size"):
        CheckCommand.from_dict({"name": "unit", "argv": ["true"], "pytest_tmpfs_size": "1g", "tmpfs_size": "4g"})


@pytest.mark.parametrize(("project_size", "lane_size", "expected"), [
    (None, None, CheckCommand.tmpfs_size), ("6g", None, "6g"), ("6g", "2g", "2g"),
])
def test_monorepo_tmpfs_inheritance(project_size, lane_size, expected):
    spec = project({"verify": {"strategy": "python_monorepo", "tmpfs_size": project_size,
                               "full_lane_resources": {"fast": {"tmpfs_size": lane_size}}, "commands": [COMMAND]}})
    run = DeclarativeVerifyProvider().build_run_spec(spec, aggregate_key="full", commit_sha=HEAD,
                                                    changed_files=(), mode="full")
    sizes = {cmd.name: cmd.tmpfs_size for cmd in run.commands}
    assert sizes["fast"] == expected
    assert sizes["typecheck"] == (project_size or CheckCommand.tmpfs_size)


def test_disabled_post_land_review_badge_with_ready_batch(tmp_path):
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    app.projects.register(project({"review": {"post_land": {"enabled": False, "batch_size": 1}}}))
    app.tasks.add_task("demo", TaskSpec("A", "Ready for review"))
    app.tasks.mark_awaiting_acceptance("demo", "A")
    trigger = app.dispatch("GET", "/v1/projects/demo/acceptance/batch-status").body["trigger"]
    assert trigger["pending_count"] == trigger["batch_size"] == 1
    html = app.dispatch("GET", "/ui/projects/demo").raw_bytes.decode()
    assert '<span class="badge st-pending">已禁用</span>' in html
    assert "可启动复审" not in html


def test_worker_rejects_stored_legacy_pre_land_gate():
    from dcp.server.routers.acceptance import pre_land_config

    spec = replace(project({}), config={"delivery": {"pre_land_review": {"mode": "gated"}}})
    with pytest.raises(ValidationError, match="delivery.pre_land_review has been unified under review.pre_land"):
        pre_land_config(spec)


def test_stored_string_false_cannot_enable_optional_review():
    spec = replace(project({}), config={"review": {"mode": "strict", "optional_review": "false"}})
    verdict = StrictSingleGenReviewGate().evaluate(spec, aggregate_key="pr:1", head_sha=HEAD,
                                                   review_input={"skip_review_requested": True}, now=0)
    assert verdict.status == "waiting" and verdict.reason == "awaiting_initial_review_generation"


def test_land_checklist_explain_context_and_detail(tmp_path, capsys):
    db = tmp_path / "state.db"
    app = ControlPlaneApp(StateDB(db))
    spec = project({"verify": {"commands": [dict(COMMAND, stage=2)]}, "protected_paths": ["src/private"],
                    "review": {"pre_land": {"mode": "gated"}, "post_land": {"enabled": True},
                               "signoff": {"human_signoff_paths": ["src/private"], "human_signoff_labels": ["audit"]}}})
    app.projects.register(spec)
    path = "src/private/app.ts"
    app.tasks.add_task("demo", TaskSpec("T", "Update", owned_paths=(path,), context={"labels": ["audit"]}))
    cli = ["--db", str(db)]
    explain = [*cli, "project", "explain", "--project", "demo", "--files", path, "--label", "audit"]
    assert main([*explain, "--json"]) == 0
    checklist = json.loads(capsys.readouterr().out)["land_checklist"]
    assert checklist["commands"][0]["stage"] == 2 and checklist["commands"][0]["matched"] == [path]
    assert checklist["protected_paths"] == {"src/private": [path]}
    assert checklist["human_signoff"] == {"required": True, "reasons": ["human_signoff_path:src/private",
                                                                        "human_signoff_label:audit"]}
    assert checklist["review"]["reviewer_families"]["pre_land"] == ["claude", "gemini"]
    assert main([*explain, "--text"]) == 0
    output = capsys.readouterr().out
    assert "本次合入检查清单" in output and all(line in output for line in checklist["summary"])
    assert main([*cli, "task", "context", "--project", "demo", "--id", "T"]) == 0
    context = json.loads(capsys.readouterr().out)["context"]["land_checklist"]
    assert context["basis"] == "delivery_scope" and context["commands"] == checklist["commands"]
    assert context["summary"][1:] == checklist["summary"]
    assert app.dispatch("GET", "/v1/projects/demo/tasks/T").body["task"]["land_checklist"] == context


def test_checklist_explains_exemption_and_stage_specific_families(tmp_path):
    from dcp.server.routers.policy_explain import task_land_checklist

    app = ControlPlaneApp(StateDB(tmp_path / "state.db"))
    spec = project({"verify": {"commands": [{"cmd": ["true"]}]}, "review": {
        "pre_land": {"mode": "gated", "exempt_labels": ["archive"], "auto_route_by_author": False,
                     "default_reviewers": ["api"], "reviewers": {
                         "api": {"harness": "http_llm", "model": "opaque-v1", "family": "new-family"}}},
        "post_land": {"enabled": False}}})
    app.projects.register(spec)
    plugin = app.plugins.get(spec.adapter)
    for tid, path in (("NOTE", "docs/readme.md"), ("CODE", "src/check.py")):
        app.tasks.add_task("demo", TaskSpec(tid, tid, owned_paths=(path,), context={"labels": ["archive"]}))
    exempt = task_land_checklist(spec, plugin, app.tasks.get("demo", "NOTE"))
    assert exempt["review"]["pre_land"]["skip_reason"] == "policy_exempt"
    assert exempt["review"]["reviewer_families"] == {}
    assert any("免审" in line for line in exempt["summary"])
    checked = task_land_checklist(spec, plugin, app.tasks.get("demo", "CODE"))
    assert checked["review"]["pre_land"]["skip_reason"] is None
    assert checked["review"]["reviewer_families"] == {"pre_land": ["new-family"]}
    app.tasks.update_task_context("demo", "CODE", {"requires_human_signoff": True})
    signed = task_land_checklist(spec, plugin, app.tasks.get("demo", "CODE"))["human_signoff"]
    assert signed["required"] and "任务已要求人工签收" in signed["reasons"]


@pytest.mark.parametrize("change", ["profile_removed", "missing_file", "malformed_file"])
def test_task_reads_survive_unavailable_reviewer_config(tmp_path, monkeypatch, capsys, change):
    local = tmp_path / "harnesses.toml"
    local.write_text('[reviewers.remote_only]\ncli = "codex"\nmodel = "remote-model"\n')
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(local))
    db = tmp_path / "state.db"
    app = ControlPlaneApp(StateDB(db))
    app.projects.register(project({"review": {"pre_land": {"mode": "gated", "default_reviewers": ["remote_only"]}}}))
    app.tasks.add_task("demo", TaskSpec("T", "Still readable", description="Full contract"))
    if change == "missing_file":
        local.unlink()
    else:
        local.write_text("" if change == "profile_removed" else "[invalid")
    path = "/v1/projects/demo/tasks/T"
    detail = app.dispatch("GET", path)
    assert detail.status == 200 and detail.body["description"] == "Full contract"
    checklist = detail.body["task"]["land_checklist"]
    assert checklist["available"] is False and checklist["error"] in checklist["summary"][0]
    if change == "profile_removed":
        assert "review.pre_land.default_reviewers[0]" in checklist["error"]
    for query in ({}, {"view": "author"}):
        context = app.dispatch("GET", path + "/context", query=query)
        assert context.status == 200 and context.body["context"]["land_checklist"] == checklist
    assert main(["--db", str(db), "task", "show", "--project", "demo", "--id", "T"]) == 0
    assert json.loads(capsys.readouterr().out)["task"]["land_checklist"] == checklist


def test_checklist_routes_owned_high_impact_directory_with_exempt_label(tmp_path):
    app = ControlPlaneApp(StateDB(tmp_path / "db"))
    app.projects.register(project({"review": {"pre_land": {
        "mode": "gated", "exempt_labels": ["archive"], "high_impact_path_prefixes": ["docs/prod/"],
    }}}))
    app.tasks.add_task("demo", TaskSpec("T", "Archive", owned_paths=("docs/prod",), context={"labels": ["archive"]}))
    checklist = app.dispatch("GET", "/v1/projects/demo/tasks/T").body["task"]["land_checklist"]
    pre = checklist["review"]["pre_land"]
    assert pre["profile"] == "code_strict" and pre["high_risk"] and pre["skip_reason"] is None
    assert checklist["review"]["reviewer_families"]["pre_land"]
    assert all("免审" not in line for line in checklist["summary"])


@pytest.mark.parametrize("text_mode", [True, False])
def test_explain_legacy_plan_without_checklist(monkeypatch, capsys, text_mode):
    from dcp.cli import project_policy

    plan = {"project_id": "demo", "verify": {"commands": []}}
    monkeypatch.setattr(project_policy.sys.stdout, "isatty", lambda: True)
    client = SimpleNamespace(request=lambda *args: plan)
    args = SimpleNamespace(action="explain", project="demo", files=["file"], label=[], text=text_mode, json=False)
    emitted = []
    assert project_policy.inspect_policy(args, client, emitted.append) == 0
    if text_mode:
        assert "服务端未返回检查清单" in capsys.readouterr().out and not emitted
    else:
        assert emitted == [plan]
