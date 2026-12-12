"""Authenticated advisory snapshots, kept separate from claim renewal and delivery."""
import time

from ...core.errors import ConflictError, StaleClaimError
from ...core.schema import check_exact_keys, check_text, require
from ...core.tasks.path_inputs import candidate_paths
from ...core.tasks.path_scope import path_capabilities
from .base import HttpResponse
from .compound import present_candidate_compound


def with_observation_offer(app, task, body):
    """Negotiate outside the author packet so unattended prompts remain compact."""
    if task.state != "claimed" or not task.claim_token:
        return HttpResponse(200, body)
    spec = app.projects.get(task.project_id).spec
    caps = path_capabilities(spec.config)
    if caps["observations"]:
        current = app.tasks.path_observations(task.project_id, task.task_id)
        body["path_observation"] = {
            **caps, "version": 1, "owner_gen": task.context.get("owner_gen", 0),
            "target_branch": (spec.config.get("merge") or {}).get("target_branch", spec.default_branch),
            "revision": current["revision"],
        }
    return HttpResponse(200, body)


def _validate_author(task, token, owner):
    if (task.claim_token != token or task.context.get("owner_gen", 0) != owner
            or task.state != "claimed" or (task.claim_lease_until is not None and task.claim_lease_until <= time.time())):
        raise StaleClaimError("Read the current claim before reporting worktree paths.")


def handle_path_observations(self, params, raw_body, headers, query):
    pid, tid = params["pid"], params["tid"]
    self._authenticate(headers, "tasks:write", pid)
    body = check_exact_keys(self._parse_json(raw_body), {"claim_token", "expected_owner_gen", "expected_revision"},
                            "path observation", optional={"paths", "added_paths", "complete", "present"})
    token = check_text(body["claim_token"], "claim_token", allow_whitespace=False)
    owner, revision = body["expected_owner_gen"], body["expected_revision"]
    require(type(owner) is int and owner >= 0 and type(revision) is int and revision >= 0,
            "owner generation and observation revision must be nonnegative integers")
    present = body.get("present", False)
    require(type(present) is bool, "present must be a boolean")
    if present:
        self._authenticate(headers, "tasks:read", pid)
    spec = self.projects.get(pid).spec
    if not path_capabilities(spec.config)["observations"]:
        raise ConflictError("This project does not accept worktree reports. Check dcp guide.")
    task = self.tasks.get(pid, tid)
    _validate_author(task, token, owner)
    if "paths" in body:
        require(body.get("complete") is True, "Only complete snapshots can replace a report.")
        report = self.tasks.observe_paths(pid, tid, claim_token=token, paths=body["paths"],
                                          added_paths=body.get("added_paths", ()),
                                          expected_owner_gen=owner, expected_revision=revision)
        result = {key: report[key] for key in ("revision", "changed", "accepted", "conflicts")}
    else:
        # A heartbeat can register a snapshot without presenting any suggestions.
        require(present and "added_paths" not in body and "complete" not in body,
                "A complete path report or a presentation request is required.")
        report = self.tasks.path_observations(pid, tid)
        if report["revision"] != revision:
            raise ConflictError("Stale observation. Refresh the task context.")
        result = {"revision": revision, "accepted": True, "changed": False, "conflicts": []}

    if present and result["accepted"] and report["paths"]:
        def validate(conn, live, expected, paths):
            current = self.tasks.path_observations(pid, tid, conn=conn)
            return current["revision"] == expected and tuple(current["paths"]) == paths

        result.update(present_candidate_compound(
            self.db, spec, task, candidate_paths(report["paths"]), observation_rev=report["revision"],
            validate_observation=validate,
        ))
    return HttpResponse(200, result)
