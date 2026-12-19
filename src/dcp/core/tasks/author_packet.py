"""A single path projection for the CLI, unattended workers and HTTP authors."""
import csv
import hmac
import io
import math
import shlex
import time
from urllib.parse import quote

from ..schema import canonical_bytes
from .models import paths_overlap
from .path_reservations import _PathReservations
from .path_scope import ADAPTIVE_DELIVERY_ENABLED, requires_path_declaration, resolve_path_scope_policy


# Apply this at the output boundary, after policy selection and card attribution.
_PATH_DIAGNOSTICS = frozenset({
    "owned_paths", "reserved_paths", "delivery_scope", "active_other_leases",
    "claim_lease_until", "path_domains", "changed_files", "path_conflict",
})


def release_args(packet, conflict):
    """Request the holder's actual prefix, which may contain commas or spaces."""
    holder = conflict["holder_task_id"]
    if holder.startswith("operation:"):
        return ("status", "--project", packet["project_id"], "--operation", holder.removeprefix("operation:"))
    paths = io.StringIO()
    csv.writer(paths, lineterminator="").writerow([conflict.get("held_path", conflict["path"])])
    return ("msg", "request-release", "--project", packet["project_id"],
            "--from-task", packet["task_id"], "--to-task", conflict["holder_task_id"],
            "--paths", paths.getvalue())


def _blocking_path(packet, paths, db):
    # The plan survives a partial or final release. Never prompt a holder to
    # surrender a prefix that this author has already handed off.
    if packet.get("claim_token") or packet.get("state") in ("claimed", "verifying"):
        paths = packet.get("reserved_paths", paths)
    if not paths or packet.get("state") in ("awaiting_acceptance", "done", "cancelled"):
        return None
    if db is not None:
        # A shared reservation has no lease row but can still block a parent claim.
        with db.read() as conn:
            reservations = _PathReservations(conn, packet["project_id"], excluding=packet["task_id"])
            if reservations.policy.parallel_paths:
                # A plan cannot block a claim. Only an actual write or an
                # explicit lease request warrants a coordination prompt.
                return None
            if blocked := reservations.conflict(paths):
                return blocked[:3]
        return None

    # Older servers supply only exclusive lease rows. Never forward peer sessions.
    for row in packet.get("active_other_leases") or ():
        held, holder = row.get("path_prefix"), row.get("task_id")
        if not held or not holder or holder == packet["task_id"]:
            continue
        for path in paths:
            if paths_overlap(path, held):
                return path, held, holder
    return None


def _resolve_author_path_policy(packet, *, db=None, config=None):
    if config is not None:
        return resolve_path_scope_policy(config)
    project_id = packet.get("project_id")
    if db is not None and isinstance(project_id, str) and project_id:
        with db.read() as conn:
            return _PathReservations(conn, project_id).policy
    return None


def _author_visible_paths(packet, owned, *, policy=None):
    if (policy is None or policy.mode != "adaptive"
            or not ADAPTIVE_DELIVERY_ENABLED or not policy.parallel_paths):
        return owned
    # Keep legacy pre-parallel claims intact; explicit parallel leases live in exclusive_paths.
    if packet.get("reserved_paths") and "exclusive_paths" not in packet:
        return owned
    return [path for path in owned if requires_path_declaration(path, policy, added=False)]


def lean_author_packet(packet, *, db=None, config=None):
    """Project an enriched legacy packet without mutating the record or its evidence."""
    policy = _resolve_author_path_policy(packet, db=db, config=config)
    owned = list(packet.get("owned_paths") or ())
    paths = _author_visible_paths(packet, owned, policy=policy)
    result = {k: v for k, v in packet.items() if k not in _PATH_DIAGNOSTICS}
    result["paths"] = paths
    if blocked := _blocking_path(packet, owned, db):
        requested, held, holder = blocked
        conflict = {"path": requested, "holder_task_id": holder, "reason": "path_lease_conflict"}
        if requested != held:
            conflict["held_path"] = held
        conflict["next_action"] = shlex.join(("dcp", *release_args(packet, conflict)))
        result["path_conflict"] = conflict
    return result


def _read_fingerprint(binding, *, legacy=False):
    """Scope a non-authorizing presentation hint to one task, claim and owner."""
    notes = binding.get("context") if isinstance(binding.get("context"), dict) else {}
    token, owner = binding.get("claim_token"), binding.get("owner_thread")
    epoch = binding.get("claimed_at", notes.get("claimed_at"))
    generation = binding.get("owner_gen", notes.get("owner_gen"))
    if (not isinstance(token, str) or not token or not isinstance(owner, str) or not owner
            or (type(epoch) is not int and (type(epoch) is not float or not math.isfinite(epoch)))):
        return None
    # A pre-generation pointer still has the token, epoch and exact owner.
    # Never retry a mismatched modern fingerprint as a legacy one.
    if legacy or generation is None:
        generation = None
    elif type(generation) is not int or generation < 1:
        return None
    fields = ["dcp.author-read", binding["project_id"], binding["task_id"], owner, epoch, generation]
    digest = hmac.digest(token.encode(), canonical_bytes(fields), "sha256").hex()
    return ("v0." if generation is None else "v1.") + digest


def author_read_status(query, task, ctx):
    """Negotiate read intent outside the prompt. Omitted intent retains the original raw API."""
    if "read_intent" not in query and "binding" not in query:
        return None
    supplied = query.get("binding", "")
    active = (task.state == "claimed" and task.claim_token and task.claim_token == ctx.get("claim_token")
              and task.owner_thread == ctx.get("owner_thread") and task.context.get("claimed_at") == ctx.get("claimed_at")
              and (task.claim_lease_until is None or task.claim_lease_until > time.time()))
    matched = False
    if active and query.get("read_intent") == "author" and isinstance(supplied, str) and supplied.isascii():
        expected = _read_fingerprint(task.to_dict(), legacy=supplied.startswith("v0."))
        matched = bool(expected and hmac.compare_digest(expected, supplied))
    return {"matched": matched, "owner_gen": task.context.get("owner_gen"),
            "owner_harness": task.context.get("last_owner_harness")}


def read_author_packet(request, project_id, task_id, *, full=False, binding=None):
    """Negotiate the lean author view in one read, including with a legacy Core."""
    path = f"/v1/projects/{quote(project_id, safe='')}/tasks/{quote(task_id, safe='')}/context"
    query = "full=true" if full else "view=author&paths=lean"
    if not full:
        proof = None
        if binding and (binding.get("project_id"), binding.get("task_id")) == (project_id, task_id):
            proof = _read_fingerprint(binding)
        query += f"&read_intent=author&binding={proof}" if proof else "&read_intent=preview"
    packet = request("GET", f"{path}?{query}")["context"]
    if full or ("paths" in packet and "owned_paths" not in packet):
        return packet
    return lean_author_packet(packet)
