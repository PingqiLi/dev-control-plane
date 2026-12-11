"""CLI access to current board health."""
from .client import _q


def run_patrol_command(*, project_id, args, client, emit) -> int:
    path = f"/v1/projects/{_q(project_id)}/patrol"
    snapshot = client.request("POST", path + "/run", {}) if args.action == "run" else client.request("GET", path)
    emit(snapshot)
    return 0
