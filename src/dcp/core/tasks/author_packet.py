"""A single path projection for the CLI, unattended workers and HTTP authors."""
import csv
import io
import shlex
from urllib.parse import quote

from .models import paths_overlap
from .path_reservations import _PathReservations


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


def lean_author_packet(packet, *, db=None):
    """Project an enriched legacy packet without mutating the record or its evidence."""
    paths = list(packet.get("owned_paths") or ())
    result = {k: v for k, v in packet.items() if k not in _PATH_DIAGNOSTICS}
    result["paths"] = paths
    if blocked := _blocking_path(packet, paths, db):
        requested, held, holder = blocked
        conflict = {"path": requested, "holder_task_id": holder, "reason": "path_lease_conflict"}
        if requested != held:
            conflict["held_path"] = held
        conflict["next_action"] = shlex.join(("dcp", *release_args(packet, conflict)))
        result["path_conflict"] = conflict
    return result


def read_author_packet(request, project_id, task_id, *, full=False):
    """Negotiate the lean author view in one read, including with a legacy Core."""
    path = f"/v1/projects/{quote(project_id, safe='')}/tasks/{quote(task_id, safe='')}/context"
    query = "full=true" if full else "view=author&paths=lean"
    packet = request("GET", f"{path}?{query}")["context"]
    if full or ("paths" in packet and "owned_paths" not in packet):
        return packet
    return lean_author_packet(packet)
