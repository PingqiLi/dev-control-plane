"""HTTP router mixin for minimal CI test failure history query, notes, and fail-closed targeted rerun."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from ...core.verify_policy import new_verify_attempt_id
from ...core.errors import NotFoundError, ValidationError
from ...core.schema import check_git_sha
from ...core.test_failures import TestFailureStore
from ...pipeline.targeted_rerun import validate_targeted_nodeids
from ...pipeline.failure_comparison import compare_failure
from ...core import continuation_recovery
from .base import HttpResponse


def _resolve_head_commit(spec_config: dict[str, Any], default_branch: str) -> str | None:
    repo_path = (spec_config.get("verify") or {}).get("repo_path")
    if not repo_path or not Path(str(repo_path)).exists():
        return None
    branch = str((spec_config.get("merge") or {}).get("target_branch") or default_branch)
    proc = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "--verify", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return None


class TestFailuresRouterMixin:
    """Minimal endpoints under ``/v1/projects/{pid}/test-failures...``."""

    db: Any
    ops: Any
    plugins: Any
    projects: Any
    test_failures: TestFailureStore
    verifier: Any

    def _handle_list_test_failures(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "operations:read", pid)  # type: ignore[attr-defined]
        self.projects.get(pid)
        raw_limit = query.get("limit")
        try:
            limit = int(raw_limit) if raw_limit else 100
        except ValueError as exc:
            raise ValidationError("limit must be an integer") from exc
        cases = self.test_failures.list_cases(
            pid,
            status=str(query["status"]).strip() if query.get("status") else None,
            last_outcome=str(query["last_outcome"]).strip() if query.get("last_outcome") else None,
            task_id=str(query["task_id"]).strip() if query.get("task_id") else None,
            run_id=str(query["run_id"]).strip() if query.get("run_id") else None,
            lane=str(query["lane"]).strip() if query.get("lane") else None,
            nodeid=str(query["nodeid"]).strip() if query.get("nodeid") else None,
            commit_sha=str(query["commit_sha"]).strip() if query.get("commit_sha") else None,
            limit=limit,
        )
        return HttpResponse(200, {"project_id": pid, "count": len(cases), "cases": cases})

    def _handle_get_test_failure(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        case_id = params["case_id"]
        self._authenticate(headers, "operations:read", pid)  # type: ignore[attr-defined]
        self.projects.get(pid)
        raw_limit = query.get("occurrence_limit")
        try:
            occ_limit = int(raw_limit) if raw_limit else 200
        except ValueError as exc:
            raise ValidationError("occurrence_limit must be an integer") from exc
        case = self.test_failures.get_case(pid, case_id, occurrence_limit=occ_limit)
        case["comparison"] = compare_failure(self.db, pid, case_id, operations=self.ops)
        return HttpResponse(200, {"case": case})

    def _handle_note_test_failure(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        case_id = params["case_id"]
        self._authenticate(headers, "tasks:write", pid)  # type: ignore[attr-defined]
        self.projects.get(pid)
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        note = body.get("note")
        if note is not None and not isinstance(note, str):
            raise ValidationError("note must be a string")
        status = body.get("status")
        if status is not None and not isinstance(status, str):
            raise ValidationError("status must be a string ('open' or 'resolved')")
        resolved_run_id = body.get("resolved_run_id")
        if resolved_run_id is not None and not isinstance(resolved_run_id, str):
            raise ValidationError("resolved_run_id must be a string")
        resolved_commit_sha = body.get("resolved_commit_sha")
        if resolved_commit_sha is not None:
            resolved_commit_sha = check_git_sha(resolved_commit_sha, "resolved_commit_sha")
        updated = self.test_failures.update_note(
            pid,
            case_id,
            note=note,
            status=status.strip() if isinstance(status, str) else None,
            resolved_run_id=resolved_run_id.strip() if isinstance(resolved_run_id, str) and resolved_run_id.strip() else None,
            resolved_commit_sha=resolved_commit_sha,
        )
        return HttpResponse(200, {"case": updated})

    def _handle_rerun_test_failures(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        principal = self._authenticate(headers, "verify:run", pid)  # type: ignore[attr-defined]
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        proj = self.projects.get(pid)
        if proj.state != "active":
            continuation_recovery.record_pause_and_raise(self.db, pid, body, op_kind="verify")

        raw_case_ids = body.get("case_ids") or []
        raw_nodeids = body.get("nodeids") or []
        if not isinstance(raw_case_ids, list) or not all(isinstance(c, str) for c in raw_case_ids):
            raise ValidationError("case_ids must be a list of strings")
        if not isinstance(raw_nodeids, list) or not all(isinstance(n, str) for n in raw_nodeids):
            raise ValidationError("nodeids must be a list of strings")
        run_id = str(body.get("run_id") or "").strip() or None
        task_id = str(body.get("task_id") or "").strip() or None
        lane = str(body.get("lane") or "").strip() or None
        if not (raw_case_ids or raw_nodeids or run_id or task_id):
            raise ValidationError(
                "provide at least one selector (case_ids, nodeids, run_id, or task_id); "
                "refusing to fall back to full suite rerun"
            )

        resolved = self.test_failures.resolve_targeted_nodeids(
            pid,
            case_ids=tuple(c.strip() for c in raw_case_ids if c.strip()),
            nodeids=tuple(n.strip() for n in raw_nodeids if n.strip()),
            run_id=run_id,
            task_id=task_id,
            lane=lane,
        )
        if resolved["missing_case_ids"]:
            raise NotFoundError(f"test failure case(s) not found: {resolved['missing_case_ids']}")
        nodeids = resolved["nodeids"]
        if not nodeids:
            if resolved["unknown_cases"]:
                raise ValidationError(
                    "cannot run targeted rerun: failure evidence is unknown (exact pytest nodeids were not "
                    "captured for the selected run/case); refusing to fall back to full suite"
                )
            raise ValidationError(
                "cannot run targeted rerun: no runnable pytest nodeids matched the requested selector; "
                "refusing to fall back to full suite"
            )
        validated_nodes = list(validate_targeted_nodeids(nodeids))

        eff_lane = lane or (resolved["lanes"][0] if len(resolved["lanes"]) == 1 else None)
        raw_commit = str(body.get("commit_sha") or "").strip()
        if raw_commit and raw_commit != "HEAD":
            commit_sha = check_git_sha(raw_commit, "commit_sha")
        else:
            commit_sha = None
            if run_id:
                # A later observation of this case may belong to an entirely different candidate.
                with self.db.read() as conn:
                    run = conn.execute(
                        "SELECT commit_sha FROM verification_runs WHERE project_id=? AND run_id=?", (pid, run_id),
                    ).fetchone()
                if not run:
                    raise NotFoundError("selected verification run is unavailable; specify an explicit commit")
                commit_sha = run["commit_sha"]
            elif raw_case_ids:
                commit_sha = self.test_failures.get_case(pid, raw_case_ids[0].strip())["last_commit_sha"]
            elif task_id:
                cases = self.test_failures.list_cases(pid, task_id=task_id, limit=1)
                if cases:
                    commit_sha = cases[0]["last_commit_sha"]
            if not commit_sha:
                commit_sha = _resolve_head_commit(proj.spec.config, proj.spec.default_branch)
            if not commit_sha:
                raise ValidationError("commit_sha is required when repository HEAD cannot be resolved")
            commit_sha = check_git_sha(commit_sha, "commit_sha")

        base_sha = body.get("base_sha")
        if base_sha is not None:
            base_sha = check_git_sha(base_sha, "base_sha")

        agg = str(body.get("aggregate_key") or "").strip()
        if not agg:
            if task_id:
                agg = f"task:{task_id}"
            elif run_id:
                agg = f"rerun:{run_id}"
            elif raw_case_ids:
                agg = f"rerun:{raw_case_ids[0].strip()}"
            else:
                agg = f"rerun:{commit_sha[:12]}"

        # Fail fast before queuing if no rewritable pytest lane exists in the project's verification plan!
        plugin = self.plugins.get(proj.spec.adapter)
        preview_plan = self.verifier.build_run_spec(
            proj.spec,
            plugin,
            aggregate_key=agg,
            commit_sha=commit_sha,
            mode="full",
            targeted_nodeids=tuple(validated_nodes),
            targeted_lane=eff_lane,
        )

        op_id = str(body.get("operation_id") or "").strip() or new_verify_attempt_id()
        op_payload: dict[str, Any] = {
            "commit_sha": commit_sha,
            "base_sha": base_sha,
            "changed_files": [],
            "mode": "targeted_rerun",
            "allow_reuse": False,
            "targeted_nodeids": validated_nodes,
            "targeted_lane": eff_lane,
        }
        if task_id:
            op_payload["task_id"] = task_id
        op, created = self.ops.submit(
            project_id=pid,
            operation_id=op_id,
            aggregate_key=agg,
            kind="verify",
            payload=op_payload,
            authority={"principal": principal.name},
        )
        return HttpResponse(
            202,
            {
                "created": created,
                "mode": "targeted_rerun",
                "is_authoritative_ci": False,
                "commit_sha": commit_sha,
                "targeted_nodeids": validated_nodes,
                "targeted_lane": eff_lane,
                "selected_lanes": [c.name for c in preview_plan.commands],
                "unknown_cases_skipped": resolved["unknown_cases"],
                "operation": op.to_dict(),
            },
        )
