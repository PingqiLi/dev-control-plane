"""Bind GitHub delivery checks to the observed PR and its projected result."""

from datetime import datetime
from pathlib import Path
import re
import subprocess

from ..core.errors import ConflictError, ValidationError
from ..core.schema import check_git_sha
from ..pipeline.merge import is_commit_ancestor
from ..plugins.protocol import validate_post_merge
from ..plugins.strict_review import StrictSingleGenReviewGate, effective_review_mode


def requires_live_review(spec, gate):
    return isinstance(gate, StrictSingleGenReviewGate) or effective_review_mode(spec, gate) in (
        "strict", "strict_single_gen", "github_approval",
    )


def review_observation(snapshot):
    """Collect submitted reviews across PR heads, keeping thread findings independent."""
    generations = []
    findings = []
    latest_decisions = {}
    # The provider requests reviews(last: 50) without a pagination cursor.
    incomplete = not snapshot.complete or len(snapshot.reviews) >= 50
    for review in snapshot.reviews:
        rid = review.get("id")
        head = (review.get("commit") or {}).get("oid")
        state = review.get("state")
        author = (review.get("author") or {}).get("login")
        if state == "COMMENTED":
            # GitHub stores a thread reply on the comment, leaving the review body empty.
            if not (review.get("body") or "").strip():
                continue
            if not author or not snapshot.author_login:
                incomplete = True
                continue
            if author.casefold() == snapshot.author_login.casefold():
                continue
        terminal = None
        if not rid or not head or state not in ("PENDING", "APPROVED", "COMMENTED", "CHANGES_REQUESTED", "DISMISSED"):
            incomplete = True
            continue
        if state != "PENDING":
            try:
                submitted = datetime.fromisoformat(review["submittedAt"].replace("Z", "+00:00"))
                if submitted.tzinfo is None:
                    raise ValueError("missing UTC offset")
                terminal = submitted.timestamp()
            except (AttributeError, KeyError, TypeError, ValueError):
                incomplete = True
        generations.append({"id": rid, "head_sha": head, "state": state, "terminal_at": terminal})
        if state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest_decisions[author.casefold() if author else rid] = (state, rid, head)

    approvals = 0
    for state, rid, head in latest_decisions.values():
        if state == "CHANGES_REQUESTED":
            findings.append({"id": rid, "severity": "unknown", "summary": state, "resolved": False})
        elif state == "APPROVED" and head == snapshot.head_sha:
            approvals += 1

    for thread in snapshot.review_threads:
        comments = (thread.get("comments") or {}).get("nodes") or []
        summary = str(comments[0].get("body") or "")[:500] if comments else ""
        severity = re.search(r"\bP[0-3]\b", summary, re.IGNORECASE)
        findings.append({"id": thread.get("id"), "path": thread.get("path"),
                         "severity": severity[0].upper() if severity else "unknown",
                         "resolved": thread.get("isResolved") is True, "summary": summary})
    return {"generations": generations, "findings": findings, "observation_incomplete": incomplete,
            "approvals": approvals}


def record_review_observation(db, spec, number, snapshot):
    observation = review_observation(snapshot)
    generations = observation["generations"]
    repo = spec.config.get("verify", {}).get("repo_path")
    if generations and generations[-1]["head_sha"] != snapshot.head_sha:
        if repo:
            try:
                reviewed = check_git_sha(generations[-1]["head_sha"], "review.commit.oid")
                observation["descendant_of_reviewed_head"] = is_commit_ancestor(Path(repo), reviewed, snapshot.head_sha)
            except (OSError, subprocess.SubprocessError, ValidationError):
                observation["observation_incomplete"] = True
        else:
            observation["observation_incomplete"] = True
    key = f"pr:{number}:{snapshot.head_sha}"
    with db.write() as conn:
        previous = db.kv_get_in_tx(conn, spec.project_id, "review_observations", key)
        if previous:
            for field in ("duplicate_released", "waiver", "skip_review_requested"):
                if field in previous[1]:
                    observation[field] = previous[1][field]
        db.kv_cas_put_in_tx(conn, spec.project_id, "review_observations", key, observation)
    return observation


def validate_pr_candidate(policy, spec, repo: Path, base, head, tree, paths, strategy):
    # Materialize a commit with the projected tree and the live base as first
    # parent. Validators may inspect both contents and first-parent diffs.
    parents = ["-p", base]
    if strategy == "merge":
        parents.extend(["-p", head])
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=DCP", "-c", "user.email=dcp@localhost",
         "commit-tree", tree, *parents, "-m", "Validate projected PR tree"],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode:
        raise ConflictError(f"unable to materialize candidate tree: {result.stderr.strip()}")
    candidate = check_git_sha(result.stdout.strip(), "projected PR commit")
    validate_post_merge(policy, spec, merged_commit_sha=candidate, changed_files=paths, base_sha=base)


def confirm_pr_candidate(github, spec, merged_sha, tree):
    """GitHub may create a merge object that the local mirror has not fetched."""
    commit = github.gh_exec(["api", f"repos/{spec.repository_slug}/git/commits/{merged_sha}"])
    if commit.get("sha") != merged_sha or (commit.get("tree") or {}).get("sha") != tree:
        raise ConflictError("merged PR tree differs from the validated candidate")
