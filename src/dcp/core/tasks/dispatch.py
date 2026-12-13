"""Launch independent worker claims against the same author contract as the CLI."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from subprocess import TimeoutExpired
import uuid

from ..errors import ConflictError, StaleClaimError
from ..schema import canonical_text, check_text
from .author_packet import read_author_packet


def dispatch_workers(board, project_id, host, candidates, *, request, workdir, timeout_sec, max_concurrent,
                     permission: str = "workspace_dev", clamp_permission: bool = False):
    def launch(candidate):
        task_id = candidate.task_id
        owner = f"dispatch-{task_id}-{uuid.uuid4().hex[:8]}"
        try:
            task = board.claim_task(project_id, task_id, owner_thread=owner, harness=host.name,
                                    _dispatch_limit=max_concurrent)
        except ConflictError:
            # Another dispatcher may have claimed the task, path or last free slot.
            return None
        address = dict(task_id=task_id, claim_token=task.claim_token, owner_thread=owner)
        try:
            packet = read_author_packet(request, project_id, task_id, binding=task.to_dict())
            if packet.get("claim_token") != task.claim_token:
                raise StaleClaimError("dispatch claim changed before worker launch")
            cwd = workdir(task) if callable(workdir) else workdir
            try:
                result = host.headless_run.run(mode="workspace_write" if permission == "workspace_dev" else permission,
                                               permission=permission, clamp_permission=clamp_permission,
                                               prompt=canonical_text(packet),
                                               workdir=Path(cwd or "."), timeout_sec=timeout_sec)
            except (TimeoutError, TimeoutExpired):
                return dict(address, effective_permission=None, outcome="uncertain", detail="worker launch timed out")

            # Older runners may not report a grant. Never guess the result of a downgrade.
            address["effective_permission"] = result.get("effective_permission", None if clamp_permission else permission)
            if result.get("uncertain"):
                return dict(address, outcome="uncertain", detail=result["error"])
            if not result["ok"]:
                raise RuntimeError(result["error"])
        except StaleClaimError:
            raise
        except Exception:
            board.requeue_task(project_id, task_id, reset_failures=False, expected_claim_token=task.claim_token)
            raise

        if thread := result.get("session_id"):
            check_text(thread, "session_id", allow_whitespace=False)
            with board.db.write() as conn:
                changed = conn.execute(
                    "UPDATE tasks SET owner_thread = ?, context_json = json_set(context_json, "
                    "'$.last_owner_thread', ?, '$.owner_gen', json_extract(context_json, '$.owner_gen') + 1) "
                    "WHERE project_id = ? AND task_id = ? AND claim_token = ? AND owner_thread = ?",
                    (thread, thread, project_id, task_id, task.claim_token, owner)).rowcount
                if changed:
                    conn.execute("UPDATE path_leases SET owner_thread = ? WHERE project_id = ? AND task_id = ?",
                                 (thread, project_id, task_id))
                    address["owner_thread"] = thread
        return address

    with ThreadPoolExecutor(max_workers=max_concurrent) as pool:
        return [address for address in pool.map(launch, candidates) if address]
