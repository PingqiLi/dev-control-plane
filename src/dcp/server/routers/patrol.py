"""Current board health and explicit, authorized remediation."""
from dcp.server.services import patrol_service

from ...core.errors import ConflictError
from ...core.projects import is_patrol_enabled
from ...pipeline.patrol import board_health, run_project_patrol
from .base import HttpResponse


class PatrolRouterMixin:
    _record_patrol_event = patrol_service.record_patrol_event
    _maybe_trigger_event_patrol = patrol_service.maybe_trigger_event_patrol


    def _handle_get_patrol(self, params, raw_body, headers, query):
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)
        return HttpResponse(200, board_health(self.db, self.projects.get(pid).spec))

    def _handle_run_patrol(self, params, raw_body, headers, query):
        pid = params["pid"]
        self._authorize_ui_browser(headers, "operations:write", pid)
        spec = self.projects.get(pid).spec
        if not is_patrol_enabled(spec.config):
            raise ConflictError("patrol is disabled")
        return HttpResponse(200, run_project_patrol(self.db, spec))

    def _handle_ui_release_expired(self, params, raw_body, headers, query):
        pid = params["pid"]
        self._authorize_ui_browser(headers, "tasks:write", pid)
        self.projects.get(pid)
        return HttpResponse(200, {"released": self.tasks.expire_task_leases(project_id=pid)})
