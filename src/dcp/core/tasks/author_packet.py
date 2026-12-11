"""Read the same enriched author contract for interactive and dispatched workers."""
from urllib.parse import quote


def read_author_packet(request, project_id, task_id, *, full=False):
    """Use the project service's context builder with either local or HTTP transport."""
    path = f"/v1/projects/{quote(project_id, safe='')}/tasks/{quote(task_id, safe='')}/context"
    query = "full=true" if full else "view=author"
    return request("GET", f"{path}?{query}")["context"]
