"""Settings endpoints share the registered project and existing policy planner."""
import json

from ...core.errors import AuthorizationError, ConflictError
from ...core.schema import require
from ...pipeline.review_policy import pre_land_config
from ..responses import HttpResponse
from ..services.settings_service import manifest_linked, prepare_draft, project_settings, system_overview
from .policy_explain import explain_policy


def _json(data):
    return HttpResponse(200, data, headers={"Cache-Control": "no-store"})


class SettingsRouterMixin:
    def _settings_auth(self, headers, pid, *scopes):
        for scope in scopes[:-1]:
            try:
                return self._authorize_ui_browser(headers, scope, pid)
            except AuthorizationError:
                continue
        return self._authorize_ui_browser(headers, scopes[-1], pid)

    def _settings_permissions(self, headers, pid):
        allowed = {}
        for capability, scope in (("manage", "projects:write"), ("patrol", "operations:write")):
            try:
                self._authorize_ui_browser(headers, scope, pid)
                allowed[capability] = True
            except AuthorizationError:
                allowed[capability] = False
        try:
            self._settings_auth(headers, pid, "tasks:read", "projects:write")
            allowed["preview"] = True
        except AuthorizationError:
            allowed["preview"] = False
        return allowed

    def _handle_project_settings(self, params, raw_body, headers, query):
        pid = params["pid"]
        self._settings_auth(headers, pid, "tasks:read", "projects:read")
        return _json(project_settings(self, self.projects.get(pid)))

    def _handle_settings_page(self, params, raw_body, headers, query):
        data = self._handle_project_settings(params, raw_body, headers, query).body
        permissions = self._settings_permissions(headers, params["pid"])
        markup = self.ui_renderer.render(
            "settings", data=data, section=query.get("section"), permissions=permissions,
        )
        return HttpResponse.html(200, markup, extra_headers={"Cache-Control": "no-store"})

    def _handle_settings_explain(self, params, raw_body, headers, query):
        pid = params["pid"]
        self._settings_auth(headers, pid, "tasks:read", "projects:read")
        body = self._parse_json(raw_body)
        spec = self.projects.get(pid).spec
        plan = explain_policy(spec, self.plugins.get(spec.adapter), {
            "files": json.dumps(body.get("changed_files")), "labels": json.dumps(body.get("labels", []))})
        checklist = plan["land_checklist"]
        return _json({"verify": {"commands": checklist["commands"], "status": checklist["verification_status"]},
                      "review": checklist["review"], "signoff": checklist["human_signoff"],
                      "protected_paths": checklist["protected_paths"]})

    def _validated_settings_draft(self, project, changes):
        candidate, preview = prepare_draft(project, changes)
        pre_land_config(candidate)
        self.plugins.get(candidate.adapter)
        return candidate, preview

    def _handle_settings_preview(self, params, raw_body, headers, query):
        pid = params["pid"]
        self._settings_auth(headers, pid, "tasks:read", "projects:write")
        body = self._parse_json(raw_body)
        require(set(body) == {"changes"}, "expected a settings changes object")
        _, preview = self._validated_settings_draft(self.projects.get(pid), body["changes"])
        return _json(preview)

    def _apply_settings(self, pid, body, headers):
        self._authorize_ui_browser(headers, "projects:write", pid)
        require(set(body) == {"expected_updated_at", "changes"} and type(body.get("expected_updated_at")) in (int, float),
                "settings changes require expected_updated_at")
        project = self.projects.get(pid)
        if manifest_linked(project.spec) is not False:
            raise ConflictError("请在权威仓库的 project.toml 中应用变更")
        spec, _ = self._validated_settings_draft(project, body["changes"])
        updated = self.projects.update_config(spec, expected_updated_at=body["expected_updated_at"])
        return _json({"project_id": pid, "updated_at": updated.updated_at})

    def _handle_system_overview(self, params, raw_body, headers, query):
        self._authorize_ui_browser(headers, "projects:read", None)
        storage = self._cached_storage_metrics(wait=True)
        return _json(system_overview(self, storage, self._cached_capacity))

    def _handle_system_page(self, params, raw_body, headers, query):
        data = self._handle_system_overview(params, raw_body, headers, query).body
        markup = self.ui_renderer.render("system", data=data)
        return HttpResponse.html(200, markup, extra_headers={"Cache-Control": "no-store"})

