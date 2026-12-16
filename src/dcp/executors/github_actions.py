"""Optional GitHub Actions observer executor backed by ImmutableCache.

Projects that still use GitHub Actions can plug this executor in without
reintroducing v0.8's duplicate artifact downloads or multi-track CI contracts.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable
from typing import Any

from ..core.cache import ImmutableCache
from ..core.cas import ContentStore
from ..core.contracts import RunSpec, StepResult, VerificationResult


def _default_gh_runs_fetcher(repo_slug: str, commit_sha: str) -> list[dict[str, Any]]:
    proc = subprocess.run(
        [
            "gh",
            "api",
            f"repos/{repo_slug}/actions/runs?head_sha={commit_sha}&per_page=20",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gh api failed: {proc.stderr.strip()[:300]}")
    data = json.loads(proc.stdout)
    return list(data.get("workflow_runs", []))


class GitHubActionsExecutor:
    """Observes GitHub Actions workflow runs for an exact commit SHA."""

    name = "github_actions"

    def __init__(
        self,
        cas: ContentStore,
        cache: ImmutableCache,
        *,
        fetcher: Callable[[str, str], list[dict[str, Any]]] | None = None,
    ) -> None:
        self.cas = cas
        self.cache = cache
        self.fetcher = fetcher or _default_gh_runs_fetcher

    def execute(
        self,
        run_id: str,
        spec: RunSpec,
        *,
        repo_slug: str,
        required_workflows: tuple[str, ...] = (),
    ) -> VerificationResult:
        t0 = time.monotonic()
        try:
            runs = self.fetcher(repo_slug, spec.commit_sha)
        except Exception as exc:
            return VerificationResult(
                run_id=run_id,
                project_id=spec.project_id,
                aggregate_key=spec.aggregate_key,
                commit_sha=spec.commit_sha,
                executor=self.name,
                status="uncertain",
                steps=(),
                duration_seconds=time.monotonic() - t0,
                error=f"github_actions_unavailable: {exc}",
            )

        # Keep latest attempt per workflow name matching exact head_sha
        latest: dict[str, dict[str, Any]] = {}
        for r in runs:
            if r.get("head_sha") != spec.commit_sha:
                continue
            wf_name = str(r.get("name", "workflow"))
            prev = latest.get(wf_name)
            r_key = (int(r.get("id") or 0), int(r.get("run_attempt") or 1))
            p_key = (int(prev.get("id") or 0), int(prev.get("run_attempt") or 1)) if prev is not None else None
            if p_key is None or r_key > p_key:
                latest[wf_name] = r

        names = list(required_workflows) if required_workflows else sorted(latest.keys())
        if not names:
            return VerificationResult(
                run_id=run_id,
                project_id=spec.project_id,
                aggregate_key=spec.aggregate_key,
                commit_sha=spec.commit_sha,
                executor=self.name,
                status="uncertain",
                steps=(),
                duration_seconds=time.monotonic() - t0,
                error="no_workflow_runs_for_head",
            )

        steps: list[StepResult] = []
        any_pending = False
        any_failed = False
        for name in names:
            row = latest.get(name)
            if row is None:
                any_pending = True
                steps.append(
                    StepResult(name=name, argv=("github-actions", name), exit_code=-1, duration_seconds=0.0, tail_excerpt="missing")
                )
                continue
            status = row.get("status")
            conclusion = row.get("conclusion")
            if status != "completed":
                any_pending = True
                code = -1
            elif conclusion in ("success", "skipped", "neutral"):
                code = 0
                # Cache immutable terminal run metadata
                self.cache.put_json(
                    spec.project_id,
                    "gh_run",
                    f"{row.get('id')}:{row.get('run_attempt', 1)}",
                    row,
                )
            else:
                any_failed = True
                code = 1
            steps.append(
                StepResult(
                    name=name,
                    argv=("github-actions", name),
                    exit_code=code,
                    duration_seconds=0.0,
                    tail_excerpt=f"status={status} conclusion={conclusion} id={row.get('id')}",
                )
            )

        if any_failed:
            overall = "failed"
        elif any_pending:
            overall = "uncertain"
        else:
            overall = "passed"

        ev = self.cas.put_json(
            {"run_id": run_id, "repo": repo_slug, "commit_sha": spec.commit_sha, "status": overall, "steps": [s.to_dict() for s in steps]}
        )
        return VerificationResult(
            run_id=run_id,
            project_id=spec.project_id,
            aggregate_key=spec.aggregate_key,
            commit_sha=spec.commit_sha,
            executor=self.name,
            status=overall,
            steps=tuple(steps),
            duration_seconds=time.monotonic() - t0,
            workspace_bytes_written=ev.stored_bytes,
            evidence_cas_sha256=ev.sha256,
        )
