"""Tests for MergePolicy protocol closure, generic Alembic & strict review policies, and generic.v1 wiring."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

from dcp.core.contracts import MergePlan, ReviewVerdict, VerificationResult
from dcp.core.errors import ConflictError, ValidationError
from dcp.core.projects import ProjectSpec
from dcp.plugins.alembic_migration import (
    AlembicMergePolicy,
    resolve_migration_prefixes,
)
from dcp.plugins.generic import (
    DeclarativeMergePolicy,
    DeclarativeReviewGate,
    DeclarativeVerifyProvider,
)
from dcp.plugins.protocol import (
    MergePolicy,
    resolve_merge_lock_key,
    validate_post_merge,
)

SRC_PLUGINS = Path(__file__).resolve().parents[1] / "src" / "dcp" / "plugins"
HEAD_A = "a" * 40
HEAD_B = "b" * 40


def _spec(config: dict | None = None, *, adapter: str = "generic.v1") -> ProjectSpec:
    return ProjectSpec(
        project_id="demo",
        provider="local",
        host="localhost",
        repository_id="demo",
        repository_slug="org/demo",
        default_branch="main",
        adapter=adapter,
        config=config or {},
    )


def _passed_verification(head: str = HEAD_A) -> VerificationResult:
    return VerificationResult(
        run_id="vr-1",
        project_id="demo",
        aggregate_key="task:1",
        commit_sha=head,
        executor="local_sandbox",
        status="passed",
        steps=(),
        duration_seconds=0.5,
    )


def _approved_review() -> ReviewVerdict:
    return ReviewVerdict(status="approved", reason="clean")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _revision(rev: str, down: str | tuple[str, ...] | None = None) -> str:
    return f"revision = {rev!r}\ndown_revision = {down!r}\n"


def _make_bare_repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, Path, str]:
    bare = tmp_path / "repo.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "DCP Test")
    for rel, content in files.items():
        dst = work / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "seed")
    _git(work, "push", "origin", "main")
    return bare, work, _git(work, "rev-parse", "HEAD")


def _commit_files(work: Path, base: str, branch: str, files: dict[str, str], msg: str) -> str:
    _git(work, "checkout", "-B", branch, base)
    for rel, content in files.items():
        dst = work / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", msg)
    _git(work, "push", "-f", "origin", f"HEAD:refs/heads/{branch}")
    return _git(work, "rev-parse", "HEAD")


def test_generic_plugin_modules_are_100_percent_project_agnostic() -> None:
    generic_files = (
        SRC_PLUGINS / "protocol.py",
        SRC_PLUGINS / "generic.py",
        SRC_PLUGINS / "alembic_migration.py",
        SRC_PLUGINS / "strict_review.py",
    )
    for py_file in generic_files:
        text = py_file.read_text(encoding="utf-8")
        assert "acme" not in text.lower(), f"{py_file.name} leaked project-specific literal"
        tree = ast.parse(text, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "acme" not in alias.name.lower()
            elif isinstance(node, ast.ImportFrom):
                assert "acme" not in (node.module or "").lower()


def test_merge_policy_protocol_and_legacy_helpers() -> None:
    assert hasattr(MergePolicy, "plan_merge")
    assert hasattr(MergePolicy, "resolve_lock_key")
    assert hasattr(MergePolicy, "validate_merged_commit")

    class _LegacyMergePolicy:
        def plan_merge(self, spec, **kwargs):  # type: ignore[no-untyped-def]
            return MergePlan(allowed=True, reason="legacy_ok")

    legacy = _LegacyMergePolicy()
    spec = _spec()
    assert resolve_merge_lock_key(
        legacy,
        spec,
        target_branch="main",
        changed_files=["alembic/versions/001.py"],
    ) == (False, "branch:main")
    validate_post_merge(
        legacy,
        spec,
        merged_commit_sha=HEAD_A,
        changed_files=["alembic/versions/001.py"],
    )

    modern_spec = _spec({"merge": {"serialized_path_prefixes": ["infra/terraform/"]}})
    modern = DeclarativeMergePolicy()
    assert resolve_merge_lock_key(
        modern,
        modern_spec,
        target_branch="release",
        changed_files=["infra/terraform/main.tf"],
    ) == (True, "resource-lock:release:infra/terraform")


def test_generic_default_never_applies_alembic_versions_lock() -> None:
    policy = DeclarativeMergePolicy()
    spec = _spec({})
    changed = ("alembic/versions/0001_init.py",)

    assert policy.resolve_lock_key(spec, target_branch="main", changed_files=changed) == (
        False,
        "branch:main",
    )
    plan = policy.plan_merge(
        spec,
        aggregate_key="task:1",
        head_sha=HEAD_A,
        changed_files=changed,
        verification=_passed_verification(),
        review=_approved_review(),
    )
    assert plan.allowed is True
    assert plan.reason == "ready_to_merge"
    assert plan.queue_lock_key == "branch:main"
    # Post-merge validation is a clean no-op without migration config.
    policy.validate_merged_commit(spec, merged_commit_sha=HEAD_A, changed_files=changed)

    # Explicit empty merge.migration_prefixes disables verify.migration_prefixes too.
    override_spec = _spec(
        {"verify": {"migration_prefixes": ["db/mig/"]}, "merge": {"migration_prefixes": []}}
    )
    assert policy.resolve_lock_key(
        override_spec, target_branch="main", changed_files=("db/mig/001.py",)
    ) == (False, "branch:main")


def test_generic_alembic_validator_and_explicit_migration_prefixes(tmp_path: Path) -> None:
    bare, work, base = _make_bare_repo(
        tmp_path,
        {
            "alembic/versions/001.py": _revision("r1"),
            "db/migrations/001.py": _revision("d1"),
            "legacy/versions/000.py": _revision("old"),
        },
    )
    policy = DeclarativeMergePolicy()

    # 1. Explicit [merge] validator = "alembic" activates default alembic/versions/ chain checks
    val_spec = _spec({"verify": {"repo_path": str(bare)}, "merge": {"validator": "alembic"}})
    good_head = _commit_files(
        work, base, "good-alembic", {"alembic/versions/002.py": _revision("r2", "r1")}, "linear"
    )
    assert policy.resolve_lock_key(
        val_spec, target_branch="main", changed_files=("alembic/versions/002.py",)
    ) == (True, "migration-chain:main")
    good_plan = policy.plan_merge(
        val_spec,
        aggregate_key="task:1",
        head_sha=good_head,
        changed_files=("alembic/versions/002.py",),
        verification=_passed_verification(good_head),
        review=_approved_review(),
    )
    assert good_plan.allowed is True
    assert good_plan.reason == "migration_fifo_ready"
    assert good_plan.queue_lock_key == "migration-chain:main"
    validate_post_merge(
        policy, val_spec, merged_commit_sha=good_head, changed_files=("alembic/versions/002.py",)
    )

    fork_head = _commit_files(
        work,
        good_head,
        "fork-alembic",
        {"alembic/versions/002b.py": _revision("r2b", "r1")},
        "fork",
    )
    fork_plan = policy.plan_merge(
        val_spec,
        aggregate_key="task:2",
        head_sha=fork_head,
        changed_files=("alembic/versions/002b.py",),
        verification=_passed_verification(fork_head),
        review=_approved_review(),
    )
    assert fork_plan.allowed is False
    assert fork_plan.requires_rechain is True
    assert fork_plan.reason == "alembic_chain_conflict:heads=2,broken=0"
    with pytest.raises(ConflictError, match="alembic_chain_conflict:heads=2,broken=0"):
        validate_post_merge(
            policy,
            val_spec,
            merged_commit_sha=fork_head,
            changed_files=("alembic/versions/002b.py",),
        )

    # 2. Explicit migration_prefixes & frozen_migration_prefixes without validator="alembic"
    custom_spec = _spec(
        {
            "verify": {"repo_path": str(bare)},
            "merge": {
                "migration_prefixes": ["db/migrations/"],
                "frozen_migration_prefixes": ["legacy/versions/"],
            },
        }
    )
    # Default alembic/versions/ is NOT locked when only custom prefixes are declared
    assert policy.resolve_lock_key(
        custom_spec, target_branch="main", changed_files=("alembic/versions/002.py",)
    ) == (False, "branch:main")
    assert policy.resolve_lock_key(
        custom_spec, target_branch="main", changed_files=("db/migrations/002.py",)
    ) == (True, "migration-chain:main")
    assert policy.resolve_lock_key(
        custom_spec, target_branch="main", changed_files=("legacy/versions/000.py",)
    ) == (True, "migration-chain:main")

    frozen_plan = policy.plan_merge(
        custom_spec,
        aggregate_key="task:3",
        head_sha=base,
        changed_files=("legacy/versions/000.py",),
        verification=None,
        review=_approved_review(),
    )
    assert frozen_plan.allowed is False
    assert frozen_plan.owner_action_required is True
    assert frozen_plan.reason == "frozen_migration_prefix_modified:legacy/versions"

    unverified_plan = policy.plan_merge(
        custom_spec,
        aggregate_key="task:4",
        head_sha=base,
        changed_files=(),
        verification=_passed_verification(base),
        review=_approved_review(),
        changed_files_verified=False,
    )
    assert unverified_plan.allowed is False
    assert unverified_plan.owner_action_required is True
    assert unverified_plan.reason == "frozen_migration_diff_unavailable"

    with pytest.raises(ConflictError, match="frozen_migration_prefix_modified:legacy/versions"):
        policy.validate_merged_commit(
            custom_spec,
            merged_commit_sha=base,
            changed_files=("legacy/versions/000.py",),
        )

    # 3. auto_merge=False is honored even when Alembic validator is active
    manual_spec = _spec(
        {"verify": {"repo_path": str(bare)}, "merge": {"validator": "alembic", "auto_merge": False}}
    )
    manual_plan = policy.plan_merge(
        manual_spec,
        aggregate_key="task:5",
        head_sha=good_head,
        changed_files=("src/app.py",),
        verification=_passed_verification(good_head),
        review=_approved_review(),
    )
    assert manual_plan.allowed is False
    assert manual_plan.reason == "manual_merge_configured"


def test_generic_serialized_path_prefixes_and_combined_locks() -> None:
    policy = DeclarativeMergePolicy()
    spec = _spec(
        {
            "merge": {
                "serialized_path_prefixes": [
                    "infra/terraform/",
                    "charts",
                    "prisma/schema.prisma",
                ]
            }
        }
    )

    assert policy.resolve_lock_key(
        spec, target_branch="main", changed_files=("infra/terraform/main.tf",)
    ) == (True, "resource-lock:main:infra/terraform")
    assert policy.resolve_lock_key(
        spec, target_branch="main", changed_files=("charts/values.yaml",)
    ) == (True, "resource-lock:main:charts")
    assert policy.resolve_lock_key(
        spec, target_branch="main", changed_files=("prisma/schema.prisma",)
    ) == (True, "resource-lock:main:prisma/schema.prisma")
    assert policy.resolve_lock_key(
        spec,
        target_branch="main",
        changed_files=("infra/terraform/main.tf", "charts/values.yaml"),
    ) == (True, "resource-lock:main")
    # Strict directory boundary: sibling prefix must NOT match
    assert policy.resolve_lock_key(
        spec, target_branch="main", changed_files=("infra/terraform_v2/main.tf",)
    ) == (False, "branch:main")
    assert policy.resolve_lock_key(
        spec, target_branch="main", changed_files=("src/service.py",)
    ) == (False, "branch:main")

    plan = policy.plan_merge(
        spec,
        aggregate_key="task:1",
        head_sha=HEAD_A,
        changed_files=("infra/terraform/main.tf",),
        verification=_passed_verification(),
        review=_approved_review(),
    )
    assert plan.allowed is True
    assert plan.queue_lock_key == "resource-lock:main:infra/terraform"

    # Combined migration_prefixes + serialized_path_prefixes
    combined = _spec(
        {
            "merge": {
                "migration_prefixes": ["db/migrations/"],
                "serialized_path_prefixes": ["infra/terraform/"],
            }
        }
    )
    assert policy.resolve_lock_key(
        combined, target_branch="main", changed_files=("db/migrations/001.py",)
    ) == (True, "migration-chain:main")
    assert policy.resolve_lock_key(
        combined, target_branch="main", changed_files=("infra/terraform/vpc.tf",)
    ) == (True, "resource-lock:main:infra/terraform")
    plan_res = policy.plan_merge(
        combined,
        aggregate_key="task:2",
        head_sha=HEAD_A,
        changed_files=("infra/terraform/vpc.tf",),
        verification=_passed_verification(),
        review=_approved_review(),
    )
    assert plan_res.allowed is True
    assert plan_res.queue_lock_key == "resource-lock:main:infra/terraform"


def test_alembic_merge_policy_direct_defaults_and_resolve_prefixes() -> None:
    assert resolve_migration_prefixes({}) == ()
    assert resolve_migration_prefixes({}, default_prefixes=("alembic/versions/",)) == (
        "alembic/versions/",
    )
    assert resolve_migration_prefixes({"verify": {"migration_prefixes": ["v/"]}}) == ("v/",)
    assert resolve_migration_prefixes(
        {"verify": {"migration_prefixes": ["v/"]}, "merge": {"migration_prefixes": ["m/"]}}
    ) == ("m/",)

    policy = AlembicMergePolicy()
    spec = _spec({})
    assert policy.resolve_lock_key(
        spec, target_branch="main", changed_files=("alembic/versions/001.py",)
    ) == (False, "branch:main")
    plan = policy.plan_merge(
        spec,
        aggregate_key="task:1",
        head_sha=HEAD_A,
        changed_files=("alembic/versions/001.py",),
        verification=_passed_verification(),
        review=_approved_review(),
    )
    assert plan.allowed is True
    assert plan.reason == "merge_ready"
    assert plan.queue_lock_key == "branch:main"


@pytest.mark.parametrize("mode", ["strict_single_gen", "strict"])
def test_generic_strict_single_gen_review_gate(mode: str) -> None:
    gate = DeclarativeReviewGate()
    spec = _spec({"review": {"mode": mode, "settlement_window_seconds": 60, "optional_review": True}})

    # Incomplete observation -> uncertain
    v_inc = gate.evaluate(
        spec,
        aggregate_key="pr:1",
        head_sha=HEAD_A,
        review_input={"observation_incomplete": True},
        now=1000.0,
    )
    assert v_inc.status == "uncertain"
    assert v_inc.reason == "review_observation_incomplete"

    # Zero generations -> waiting
    v_wait0 = gate.evaluate(
        spec, aggregate_key="pr:1", head_sha=HEAD_A, review_input={}, now=1000.0
    )
    assert v_wait0.status == "waiting"
    assert v_wait0.reason == "awaiting_initial_review_generation"

    # Optional skip request when allowed
    v_skip = gate.evaluate(
        spec,
        aggregate_key="pr:1",
        head_sha=HEAD_A,
        review_input={"skip_review_requested": True},
        now=1000.0,
    )
    assert v_skip.status == "approved"
    assert v_skip.reason == "optional_review_skipped"

    # Scoped waiver approves exact head only, and never with unresolved findings
    v_waiver = gate.evaluate(
        spec,
        aggregate_key="pr:1",
        head_sha=HEAD_A,
        review_input={"waiver": {"head_sha": HEAD_A, "authorized": True}},
        now=1000.0,
    )
    assert v_waiver.status == "approved"
    assert v_waiver.reason == "scoped_review_waiver_authorized"

    v_wrong_waiver = gate.evaluate(
        spec,
        aggregate_key="pr:1",
        head_sha=HEAD_A,
        review_input={"waiver": {"head_sha": HEAD_B, "authorized": True}},
        now=1000.0,
    )
    assert v_wrong_waiver.status == "waiting"

    v_waiver_with_finding = gate.evaluate(
        spec,
        aggregate_key="pr:1",
        head_sha=HEAD_A,
        review_input={
            "waiver": {"head_sha": HEAD_A, "authorized": True},
            "findings": [{"id": "f1", "severity": "info", "resolved": False}],
        },
        now=1000.0,
    )
    assert v_waiver_with_finding.status == "blocked"
    assert v_waiver_with_finding.unresolved_counts == {"unknown": 1}

    # Duplicate generations block unless duplicate_released=True
    v_dup = gate.evaluate(
        spec,
        aggregate_key="pr:1",
        head_sha=HEAD_A,
        review_input={
            "generations": [
                {"head_sha": HEAD_A, "terminal_at": 100.0},
                {"head_sha": HEAD_A, "terminal_at": 200.0},
            ]
        },
        now=1000.0,
    )
    assert v_dup.status == "blocked"
    assert v_dup.reason == "duplicate_review_generation_detected"

    # Settlement grace window
    v_settle = gate.evaluate(
        spec,
        aggregate_key="pr:1",
        head_sha=HEAD_A,
        review_input={"generations": [{"head_sha": HEAD_A, "terminal_at": 1000.0}]},
        now=1045.0,
    )
    assert v_settle.status == "waiting"
    assert v_settle.reason == "review_settlement_window"
    assert v_settle.next_check_at == 1060.0

    # Non-descendant head blocks, proven descendant approves
    v_bad_lineage = gate.evaluate(
        spec,
        aggregate_key="pr:1",
        head_sha=HEAD_B,
        review_input={"generations": [{"head_sha": HEAD_A, "terminal_at": 1000.0}]},
        now=1100.0,
    )
    assert v_bad_lineage.status == "blocked"
    assert v_bad_lineage.reason == "head_not_descendant_of_reviewed_head"

    v_good_lineage = gate.evaluate(
        spec,
        aggregate_key="pr:1",
        head_sha=HEAD_B,
        review_input={
            "generations": [{"head_sha": HEAD_A, "terminal_at": 1000.0}],
            "descendant_of_reviewed_head": True,
            "findings": [{"id": "f1", "severity": "P2", "resolved": True}],
        },
        now=1100.0,
    )
    assert v_good_lineage.status == "approved"
    assert v_good_lineage.reason == "single_generation_settled_clean"

    # Unresolved P3 finding blocks even after settlement
    v_p3 = gate.evaluate(
        spec,
        aggregate_key="pr:1",
        head_sha=HEAD_A,
        review_input={
            "generations": [{"head_sha": HEAD_A, "terminal_at": 1000.0}],
            "findings": [{"id": "f2", "severity": "p3", "resolved": False, "summary": "nit"}],
        },
        now=1100.0,
    )
    assert v_p3.status == "blocked"
    assert v_p3.reason == "unresolved_blocking_findings"
    assert v_p3.unresolved_counts == {"P3": 1}


def test_generic_verify_provider_passes_through_check_command_resources_and_pg() -> None:
    provider = DeclarativeVerifyProvider()
    spec = _spec(
        {
            "verify": {
                "executor": "docker_host",
                "docker_image": "python:3.12",
                "pg_url_env": "FALLBACK_PG_URL",
                "pg_url_scheme": "postgresql+psycopg",
                "tmpfs_size": "6g",
                "commands": [
                    {
                        "name": "integration",
                        "cmd": ["pytest", "tests/integration"],
                        "needs_postgres": True,
                        "pg_url_env": "APP_TEST_PG_URL",
                        "pg_url_scheme": "postgresql+asyncpg",
                        "tmpfs_size": "8g",
                        "cpus": "4",
                        "memory": "8g",
                        "pids_limit": 512,
                        "pg_cpus": "2",
                        "pg_memory": "4g",
                        "pg_tmpfs_size": "2g",
                        "pg_shm_size": "1g",
                        "pg_max_connections": 200,
                    },
                    {
                        "name": "unit",
                        "cmd": ["pytest", "tests/unit"],
                    },
                ],
            }
        }
    )

    run = provider.build_run_spec(
        spec,
        aggregate_key="task:1",
        commit_sha=HEAD_A,
        changed_files=("src/app.py",),
    )
    assert len(run.commands) == 2

    integ, unit = run.commands
    assert integ.needs_postgres is True
    assert integ.pg_url_env == "APP_TEST_PG_URL"
    assert integ.pg_url_scheme == "postgresql+asyncpg"
    assert integ.tmpfs_size == "8g"
    assert integ.cpus == "4"
    assert integ.memory == "8g"
    assert integ.pids_limit == 512
    assert integ.pg_cpus == "2"
    assert integ.pg_memory == "4g"
    assert integ.pg_tmpfs_size == "2g"
    assert integ.pg_shm_size == "1g"
    assert integ.pg_max_connections == 200

    # Second command inherits verify-level PG/tmpfs defaults and keeps optional limits None
    assert unit.needs_postgres is False
    assert unit.pg_url_env == "FALLBACK_PG_URL"
    assert unit.pg_url_scheme == "postgresql+psycopg"
    assert unit.tmpfs_size == "6g"
    assert unit.cpus is None
    assert unit.memory is None
    assert unit.pids_limit is None
    assert unit.pg_max_connections is None

    # Boolean pids_limit / pg_max_connections rejected cleanly
    bad_spec = _spec(
        {"verify": {"commands": [{"name": "bad", "cmd": ["true"], "pids_limit": True}]}}
    )
    with pytest.raises(ValidationError, match="pids_limit"):
        provider.build_run_spec(
            bad_spec, aggregate_key="task:1", commit_sha=HEAD_A, changed_files=("src/app.py",)
        )




@pytest.mark.parametrize("mode", ["optional", "strict_single_gen"])
def test_review_blocking_severities_apply_to_selected_gate(mode):
    spec = _spec({"review": {"mode": mode, "settlement_window_seconds": 0, "blocking_severities": ["P0"]}})
    gate = DeclarativeReviewGate()
    observation = {"generations": [{"head_sha": HEAD_A, "terminal_at": 10}],
                   "findings": [{"id": "minor", "severity": "P3"}]}
    def verdict():
        return gate.evaluate(spec, aggregate_key="pr:1", head_sha=HEAD_A, review_input=observation, now=10)
    assert verdict().status == "approved"
    observation["findings"].append({"id": "critical", "severity": "p0"})
    assert verdict().status == "blocked"
