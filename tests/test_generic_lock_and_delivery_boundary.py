"""Regression tests for generic serialized lock resolution, delivery UI boundary, post-merge validation, and waker delegation."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import dcp.server.routers.deliver as deliver_router_mod
from dcp.core import ConflictError, ProjectSpec, StateDB, TaskSpec
from dcp.core.contracts import MergePlan, ReviewVerdict, VerificationResult
from dcp.plugins.generic import DeclarativeReviewGate, DeclarativeVerifyProvider, FileInboxWakeNotifier
from dcp.plugins.protocol import ProjectPlugin
from dcp.server import ControlPlaneApp, WorkerPool
from test_worker_pool import _init_bare_with_work, _push_feature


def _make_generic_spec(
    *,
    project_id: str = "demo",
    adapter: str = "generic.v1",
    config: dict[str, Any] | None = None,
) -> ProjectSpec:
    return ProjectSpec(
        project_id=project_id,
        provider="local",
        host="localhost",
        repository_id=f"R_{project_id}",
        repository_slug=f"org/{project_id}",
        default_branch="main",
        adapter=adapter,
        config=config or {},
    )


def test_generic_project_without_migration_config_renders_zero_resource_cards(tmp_path: Path) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "ui-plain.sqlite3"))
    app.projects.register(_make_generic_spec(project_id="plain", config={}))
    app.ops.submit(
        project_id="plain",
        operation_id="op-normal",
        aggregate_key="pr:1",
        kind="deliver",
        lock_key=None,
        payload={"changed_files": ["src/app.py"]},
        authority={"principal": "tester"},
    )
    resp = app.dispatch("GET", "/ui/projects/plain", query={"view": "infra"})
    assert resp.status == 200
    html = resp.raw_bytes.decode("utf-8")
    assert '<section class="delivery-resource">' not in html
    assert "Alembic" not in html
    assert "数据库迁移合入" not in html
    assert "串行合入资源锁" not in html


def test_delivery_ui_migration_card_never_appends_alembic_and_supports_generic_serialized_locks(
    tmp_path: Path,
) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "ui-locks.sqlite3"))

    # 1. Explicit alembic migration prefix renders "数据库迁移合入" without hardcoding " · Alembic".
    app.projects.register(
        _make_generic_spec(
            project_id="mig-proj",
            config={"merge": {"migration_prefixes": ["alembic/versions/"]}},
        )
    )
    mig_html = app.dispatch("GET", "/ui/projects/mig-proj", query={"view": "infra"}).raw_bytes.decode("utf-8")
    assert '<section class="delivery-resource">' in mig_html
    assert "数据库迁移合入" in mig_html
    assert "Alembic" not in mig_html
    assert "空闲" in mig_html

    # 2. Project with serialized_path_prefixes renders generic "串行合入资源锁" idle, active, and historical states.
    app.projects.register(
        _make_generic_spec(
            project_id="serial-proj",
            config={"merge": {"serialized_path_prefixes": ["db/schema/"]}},
        )
    )
    app.tasks.add_task("serial-proj", TaskSpec(task_id="T-SCHEMA", title="Update SQL schema"))

    idle_html = app.dispatch("GET", "/ui/projects/serial-proj", query={"view": "infra"}).raw_bytes.decode("utf-8")
    assert '<section class="delivery-resource">' in idle_html
    idle_card = idle_html.split('<section class="delivery-resource">', 1)[1].split("</section>", 1)[0]
    assert "串行合入资源锁" in idle_card
    assert "数据库迁移合入" not in idle_card
    assert "Alembic" not in idle_card
    assert "空闲" in idle_card

    app.ops.submit(
        project_id="serial-proj",
        operation_id="op-schema-1",
        aggregate_key="task:T-SCHEMA",
        lock_key="resource-lock:main:db/schema",
        kind="deliver",
        payload={
            "task_id": "T-SCHEMA",
            "changed_files": ["db/schema/001_users.sql", "src/unrelated.py"],
        },
        authority={"principal": "tester"},
    )
    claimed = app.ops.claim_next(worker_id="w-schema")
    assert claimed is not None and claimed.claim_token

    active_html = app.dispatch("GET", "/ui/projects/serial-proj", query={"view": "infra"}).raw_bytes.decode("utf-8")
    active_card = active_html.split('<section class="delivery-resource">', 1)[1].split("</section>", 1)[0]
    assert "串行合入资源锁" in active_card
    assert "占用中" in active_card
    assert "main:db/schema" in active_card
    assert "db/schema/001_users.sql" in active_card
    assert "src/unrelated.py" not in active_card
    assert "串行资源文件" in active_card
    assert "Alembic" not in active_card

    # Finish schema op and push 13 unrelated terminal ops past the recent-12 window.
    app.ops.finish("serial-proj", claimed.operation_id, claimed.claim_token, outcome="succeeded")
    for idx in range(13):
        app.ops.submit(
            project_id="serial-proj",
            operation_id=f"op-plain-{idx}",
            aggregate_key=f"pr:{idx}",
            kind="deliver",
            payload={"changed_files": [f"src/f{idx}.py"]},
            authority={"principal": "tester"},
        )
        other = app.ops.claim_next(worker_id="w-plain")
        assert other is not None and other.claim_token
        app.ops.finish("serial-proj", other.operation_id, other.claim_token, outcome="succeeded")

    post_html = app.dispatch("GET", "/ui/projects/serial-proj", query={"view": "infra"}).raw_bytes.decode("utf-8")
    post_card = post_html.split('<section class="delivery-resource">', 1)[1].split("</section>", 1)[0]
    assert "串行合入资源锁" in post_card
    assert "空闲" in post_card
    assert "查看上次占用" in post_card
    assert "w-schema" in post_card
    assert "w-plain" not in post_card


def test_generic_v1_serialized_path_prefixes_e2e_and_no_implicit_alembic_lock(tmp_path: Path) -> None:
    bare, work, base_sha = _init_bare_with_work(tmp_path)
    sha_alembic = _push_feature(work, base_sha, "feat/alembic", {"alembic/versions/001.py": "x = 1\n"}, "alembic file")
    sha_schema_1 = _push_feature(work, base_sha, "feat/s1", {"db/schema/001.sql": "SELECT 1;\n"}, "schema 1")
    sha_schema_2 = _push_feature(work, base_sha, "feat/s2", {"db/schema/002.sql": "SELECT 2;\n"}, "schema 2")
    sha_normal = _push_feature(work, base_sha, "feat/app", {"src/app.py": "OK = True\n"}, "normal app")

    app = ControlPlaneApp(StateDB(tmp_path / "generic-locks.sqlite3"))

    # 1. Plain generic.v1 project WITHOUT migration config does NOT get an Alembic lock even on alembic/versions/.
    app.projects.register(
        _make_generic_spec(
            project_id="plain",
            config={
                "merge": {"strategy": "squash", "target_branch": "main", "local_only": True},
                "verify": {"executor": "local_sandbox", "repo_path": str(bare),
                           "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]},
            },
        )
    )
    resp_plain = app.dispatch(
        "POST",
        "/v1/projects/plain/deliver",
        raw_body=json.dumps({"aggregate_key": "pr:alembic", "commit_sha": sha_alembic}).encode(),
    )
    assert resp_plain.status == 202, resp_plain.body
    assert resp_plain.body["lock_key"] is None
    assert resp_plain.body["merge_lock_key"] == "branch:main"
    app.ops.request_cancel("plain", resp_plain.body["operation"]["operation_id"])

    # 2. generic.v1 project WITH serialized_path_prefixes serializes matching commits via resource-lock:*
    app.projects.register(
        _make_generic_spec(
            project_id="serial",
            config={
                "merge": {
                    "strategy": "squash",
                    "target_branch": "main",
                    "local_only": True,
                    "serialized_path_prefixes": ["db/schema/"],
                },
                "verify": {
                    "executor": "local_sandbox",
                    "repo_path": str(bare),
                    "commands": [{"name": "ok", "cmd": [sys.executable, "-c", "print('ok')"]}],
                },
            },
        )
    )
    r1 = app.dispatch(
        "POST",
        "/v1/projects/serial/deliver",
        raw_body=json.dumps({"aggregate_key": "pr:s1", "commit_sha": sha_schema_1}).encode(),
    )
    r2 = app.dispatch(
        "POST",
        "/v1/projects/serial/land",
        raw_body=json.dumps({"aggregate_key": "pr:s2", "commit_sha": sha_schema_2}).encode(),
    )
    r_app = app.dispatch(
        "POST",
        "/v1/projects/serial/land",
        raw_body=json.dumps({"aggregate_key": "pr:app", "commit_sha": sha_normal}).encode(),
    )
    assert r1.status == 202 and r2.status == 202 and r_app.status == 202
    assert r1.body["lock_key"] == r1.body["merge_lock_key"] == "resource-lock:main:db/schema"
    assert r2.body["lock_key"] == r2.body["merge_lock_key"] == "resource-lock:main:db/schema"
    assert r_app.body["lock_key"] is None and r_app.body["merge_lock_key"] == "branch:main"

    # First claim acquires resource-lock:main:db/schema; second claim skips locked pr:s2 and claims pr:app;
    # third claim sees nothing runnable while pr:s1 holds the serialized resource lock.
    c1 = app.ops.claim_next(worker_id="w1", project_id="serial")
    c2 = app.ops.claim_next(worker_id="w2", project_id="serial")
    c3 = app.ops.claim_next(worker_id="w3", project_id="serial")
    assert c1 is not None and c1.lock_key == "resource-lock:main:db/schema"
    assert c2 is not None and c2.aggregate_key == "pr:app" and c2.lock_key is None
    assert c3 is None

    # Finish c1 -> pr:s2 becomes claimable and lands cleanly through WorkerPool.
    app.ops.finish("serial", c1.operation_id, c1.claim_token or "", outcome="succeeded")
    app.ops.finish("serial", c2.operation_id, c2.claim_token or "", outcome="succeeded")
    pool = WorkerPool(app, concurrency=1)
    assert pool.run_once("w-land") is True
    op_s2 = app.ops.get("serial", r2.body["operation"]["operation_id"])
    assert op_s2.state == "succeeded", op_s2.error
    tree_files = set(
        subprocess.check_output(
            ["git", "--git-dir", str(bare), "ls-tree", "-r", "--name-only", "refs/heads/main"],
            text=True,
        ).splitlines()
    )
    assert "db/schema/002.sql" in tree_files
    app.workspaces.drain_warm_pool()


def test_worker_uses_validate_post_merge_contract_for_legacy_and_validating_plugins(tmp_path: Path) -> None:
    bare, work, base_sha = _init_bare_with_work(tmp_path)
    sha_ok = _push_feature(work, base_sha, "feat/ok", {"ok.txt": "ok\n"}, "ok change")
    sha_bad = _push_feature(work, base_sha, "feat/bad", {"forbidden.txt": "nope\n"}, "bad change")

    class LegacyMergePolicyNoValidator:
        def plan_merge(
            self,
            spec: ProjectSpec,
            *,
            aggregate_key: str,
            head_sha: str,
            changed_files: tuple[str, ...],
            verification: VerificationResult | None,
            review: ReviewVerdict,
            changed_files_verified: bool = True,
            skip_ci_authorized: bool = False,
        ) -> MergePlan:
            return MergePlan(allowed=True, reason="legacy_ok", strategy="squash", target_branch="main")

    validated_calls: list[tuple[str, tuple[str, ...]]] = []

    class StrictPostMergePolicy:
        def resolve_lock_key(
            self, spec: ProjectSpec, *, target_branch: str, changed_files: tuple[str, ...]
        ) -> tuple[bool, str]:
            return False, f"branch:{target_branch}"

        def plan_merge(
            self,
            spec: ProjectSpec,
            *,
            aggregate_key: str,
            head_sha: str,
            changed_files: tuple[str, ...],
            verification: VerificationResult | None,
            review: ReviewVerdict,
            changed_files_verified: bool = True,
            skip_ci_authorized: bool = False,
        ) -> MergePlan:
            return MergePlan(allowed=True, reason="strict_ok", strategy="squash", target_branch="main")

        def validate_merged_commit(
            self, spec: ProjectSpec, *, merged_commit_sha: str, changed_files: tuple[str, ...]
        ) -> None:
            validated_calls.append((merged_commit_sha, changed_files))
            if "forbidden.txt" in changed_files:
                raise ConflictError("post_merge_forbidden_file")

    app = ControlPlaneApp(StateDB(tmp_path / "post-merge.sqlite3"))
    app.plugins.register(
        ProjectPlugin(
            name="legacy.v1",
            verify=DeclarativeVerifyProvider(),
            review=DeclarativeReviewGate(),
            merge=LegacyMergePolicyNoValidator(),  # type: ignore[arg-type]
            wake=FileInboxWakeNotifier(),
        )
    )
    app.plugins.register(
        ProjectPlugin(
            name="strict.v1",
            verify=DeclarativeVerifyProvider(),
            review=DeclarativeReviewGate(),
            merge=StrictPostMergePolicy(),
            wake=FileInboxWakeNotifier(),
        )
    )
    common_cfg = {
        "merge": {"strategy": "squash", "target_branch": "main", "local_only": True, "allow_authorized_skip_ci": True},
        "verify": {"executor": "local_sandbox", "repo_path": str(bare)},
    }
    app.projects.register(_make_generic_spec(project_id="legacy-p", adapter="legacy.v1", config=common_cfg))
    app.projects.register(_make_generic_spec(project_id="strict-p", adapter="strict.v1", config=common_cfg))

    # 1. Legacy MergePolicy without validate_merged_commit lands cleanly via validate_post_merge no-op fallback.
    r_leg = app.dispatch(
        "POST",
        "/v1/projects/legacy-p/land",
        raw_body=json.dumps({"commit_sha": sha_ok, "skip_ci_reason": "local test"}).encode(),
    )
    assert r_leg.status == 202, r_leg.body
    pool = WorkerPool(app, concurrency=1)
    assert pool.run_once("w-leg") is True
    op_leg = app.ops.get("legacy-p", r_leg.body["operation"]["operation_id"])
    assert op_leg.state == "succeeded", op_leg.error
    head_after_legacy = subprocess.check_output(
        ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True
    ).strip()

    # 2. Strict MergePolicy blocks ref update when validate_merged_commit raises ConflictError.
    r_bad = app.dispatch(
        "POST",
        "/v1/projects/strict-p/land",
        raw_body=json.dumps({"commit_sha": sha_bad, "skip_ci_reason": "local test"}).encode(),
    )
    assert r_bad.status == 202, r_bad.body
    assert pool.run_once("w-strict") is True
    op_bad = app.ops.get("strict-p", r_bad.body["operation"]["operation_id"])
    assert op_bad.state == "failed"
    assert "post_merge_forbidden_file" in (op_bad.error or "")
    assert validated_calls and "forbidden.txt" in validated_calls[-1][1]
    assert (
        subprocess.check_output(["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"], text=True).strip()
        == head_after_legacy
    )




def test_engine_delivery_board_tracks_all_non_branch_serialized_locks(tmp_path: Path) -> None:
    app = ControlPlaneApp(StateDB(tmp_path / "board-locks.sqlite3"))
    app.projects.register(_make_generic_spec(project_id="demo", config={}))

    def run_terminal(op_id: str, lock_key: str | None, *, worker_id: str, ts: float) -> None:
        app.ops.submit(
            project_id="demo",
            operation_id=op_id,
            aggregate_key=f"agg:{op_id}",
            lock_key=lock_key,
            kind="deliver",
            payload={},
            authority={"principal": "tester"},
            now=ts,
        )
        claimed = app.ops.claim_next(worker_id=worker_id, project_id="demo", now=ts + 1.0)
        assert claimed is not None and claimed.claim_token
        app.ops.finish("demo", op_id, claimed.claim_token, outcome="succeeded", now=ts + 2.0)

    # Older terminal holders for distinct non-branch locks + an old branch:main op
    run_terminal("op-res-old", "resource-lock:main:db/schema", worker_id="w-old", ts=10.0)
    run_terminal("op-res-latest", "resource-lock:main:db/schema", worker_id="w-res", ts=20.0)
    run_terminal("op-custom-latest", "custom-serial:prod", worker_id="w-cust", ts=30.0)
    run_terminal("op-mig-latest", "migration-chain:main", worker_id="w-mig", ts=40.0)
    run_terminal("op-branch-old", "branch:main", worker_id="w-branch", ts=50.0)

    # Push 14 newer unlocked terminal ops so the older ops fall outside the top-12 recent window
    for idx in range(14):
        run_terminal(f"op-recent-{idx:02d}", None, worker_id="w-recent", ts=100.0 + idx * 10.0)

    board = app.ops.delivery_board("demo")
    returned_ids = {entry["operation_id"] for entry in board}

    # Latest terminal holder for EVERY non-branch serialized lock MUST be retained!
    assert "op-res-latest" in returned_ids
    assert "op-custom-latest" in returned_ids
    assert "op-mig-latest" in returned_ids
    # Superseded holder for the same lock and old branch:main op MUST NOT be kept past top-12.
    assert "op-res-old" not in returned_ids
    assert "op-branch-old" not in returned_ids


def test_core_and_server_have_zero_alembic_or_migration_lock_hardcoding() -> None:
    assert not hasattr(deliver_router_mod, "_effective_merge_config")
    assert not hasattr(deliver_router_mod, "_resolve_migration_lock_key")

    src_root = Path(__file__).resolve().parents[1] / "src" / "dcp"
    for pkg in ("core", "server"):
        for py_file in sorted((src_root / pkg).rglob("*.py")):
            text = py_file.read_text(encoding="utf-8")
            assert "migration-chain:" not in text, f"literal migration-chain: found in {py_file}"
            assert "alembic/versions/" not in text, f"literal alembic/versions/ found in {py_file}"
