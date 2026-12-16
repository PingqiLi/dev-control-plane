"""HTTP router mixin for durable operator notifications and Pull Relay."""

from __future__ import annotations
from dcp.server.services import task_notifications

from typing import Any

from ...core.errors import AuthorizationError, ValidationError
from ...core.projects import resolve_operator_notify_config
from ...pipeline.operator_notify import (
    OperatorNotificationOutbox,
    format_operator_notification_email,
)
from .base import HttpResponse


class NotifyRouterMixin:
    """Endpoints under `/v1/operator-notifications...` and helper hooks for task/patrol/worker callers."""

    auth: Any
    db: Any
    notifications: OperatorNotificationOutbox
    projects: Any

    def _authenticate_notify_relay(
        self,
        headers: dict[str, str],
        project_id: str | None = None,
        *,
        allow_scoped_list: bool = False,
    ) -> Any:
        """Authenticate a project-scoped relay, including legacy wake and project writers."""
        if self.auth is None:
            return self._authenticate(headers, "projects:write", project_id, allow_scoped_list=allow_scoped_list)  # type: ignore[attr-defined]
        principal = self.auth.authenticate_header(headers.get("authorization"))
        if not principal.scopes.intersection({"notify:relay", "wake:ack", "projects:write"}):
            raise AuthorizationError("missing scope 'notify:relay', 'wake:ack' or 'projects:write'")
        if project_id is not None:
            if "*" not in principal.projects and project_id not in principal.projects:
                raise AuthorizationError(f"not authorized for project '{project_id}'")
        elif not allow_scoped_list and "*" not in principal.projects:
            raise AuthorizationError("all-project scope required")
        return principal

    def _allowed_project_ids(self, principal: Any, requested_project_id: str | None = None) -> set[str] | None:
        if requested_project_id and "*" not in principal.projects and requested_project_id not in principal.projects:
            raise AuthorizationError(f"not authorized for project '{requested_project_id}'")
        all_pids = {p.spec.project_id for p in self.projects.list()}
        if "*" in principal.projects:
            allowed = all_pids
        else:
            allowed = all_pids & set(principal.projects)
        if requested_project_id:
            return {requested_project_id} if requested_project_id in allowed else set()
        return allowed

    def _relay_claim_projects(self, principal: Any, requested: list[str] | None) -> set[str]:
        allowed = self._allowed_project_ids(principal) or set()
        if requested is None:
            return allowed
        if requested and "*" not in principal.projects and principal.projects.isdisjoint(requested):
            raise AuthorizationError("not authorized for requested projects")
        return allowed.intersection(requested)

    _enqueue_task_operator_notification = task_notifications.enqueue_task_operator_notification
    _enqueue_task_operator_notification_in_tx = task_notifications.enqueue_task_operator_notification_in_tx
    _suppress_task_operator_notifications = task_notifications.suppress_task_operator_notifications

    def _handle_list_operator_notifications(self, params, raw_body, headers, query) -> HttpResponse:
        principal = self._authenticate(headers, "tasks:read", None, allow_scoped_list=True)  # type: ignore[attr-defined]
        req_pid = str(query.get("project_id") or "").strip() or None
        allowed = self._allowed_project_ids(principal, req_pid)
        task_id = str(query.get("task_id") or "").strip() or None
        state = str(query.get("state") or "").strip() or None
        raw_limit = query.get("limit")
        try:
            limit = int(raw_limit) if raw_limit else 50
        except ValueError as exc:
            raise ValidationError("limit must be an integer") from exc
        items = self.notifications.list_notifications(
            project_ids=allowed,
            project_id=req_pid if (req_pid and allowed and req_pid in allowed) else None,
            task_id=task_id,
            state=state,
            limit=limit,
        )
        return HttpResponse(200, {"notifications": items})

    def _handle_operator_notifications_health(self, params, raw_body, headers, query) -> HttpResponse:
        principal = self._authenticate(headers, "tasks:read", None, allow_scoped_list=True)  # type: ignore[attr-defined]
        req_pid = str(query.get("project_id") or "").strip() or None
        allowed = self._allowed_project_ids(principal, req_pid) or set()
        summaries: dict[str, dict[str, Any]] = {}
        for proj in self.projects.list():
            pid = proj.spec.project_id
            if pid not in allowed:
                continue
            summaries[pid] = self.notifications.status_summary(pid, proj.spec.config)
        return HttpResponse(200, {"projects": summaries})

    def _handle_claim_operator_notifications(self, params, raw_body, headers, query) -> HttpResponse:
        principal = self._authenticate_notify_relay(headers, allow_scoped_list=True)
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        req_pids = body.get("project_ids")
        if req_pids is not None and (not isinstance(req_pids, list) or not all(isinstance(p, str) for p in req_pids)):
            raise ValidationError("project_ids must be a list of strings")
        allowed = self._relay_claim_projects(principal, req_pids)
        transport = str(body.get("transport") or "pull_relay").strip() or "pull_relay"
        claimed_by = str(body.get("relay_id") or principal.name).strip() or principal.name
        limit = int(body.get("limit") or 10)
        lease_seconds = float(body.get("lease_seconds") or 60.0)

        # Every poll updates relay health, including empty batches.
        if transport != "pull_relay":
            raise ValidationError("operator notifications require pull_relay")
        self.notifications.record_relay_heartbeat(
            relay_id=claimed_by, project_ids=sorted(allowed), relay_ok=bool(body.get("relay_ok", True)),
            sending_enabled=body.get("sending_enabled"), last_error=body.get("last_error"),
        )

        items = self.notifications.claim_batch(
            claimed_by=claimed_by,
            project_ids=allowed,
            transport=transport,
            limit=limit,
            lease_seconds=lease_seconds,
        )
        uncertain = self.notifications.list_uncertain_with_external_id(project_ids=allowed, limit=limit)
        return HttpResponse(200, {"notifications": items, "uncertain_to_reconcile": uncertain})

    def _handle_settle_operator_notification(self, params, raw_body, headers, query) -> HttpResponse:
        principal = self._authenticate_notify_relay(headers, allow_scoped_list=True)
        nid = params["nid"]
        existing = self.notifications.get(nid)
        if self.auth is not None and "*" not in principal.projects and existing["project_id"] not in principal.projects:
            raise AuthorizationError(f"not authorized for project '{existing['project_id']}'")
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        settled = self.notifications.settle(
            nid,
            outcome=str(body.get("outcome") or ""),
            claim_token=body.get("claim_token"),
            external_id=body.get("external_id"),
            provider_id=body.get("provider_id"),
            http_status=body.get("http_status"),
            error=body.get("error"),
            retry_after_seconds=body.get("retry_after_seconds"),
        )
        sending_enabled = body.get("sending_enabled")
        relay_ok = body.get("relay_ok")
        if isinstance(sending_enabled, bool) or isinstance(relay_ok, bool):
            self.notifications.record_relay_heartbeat(
                relay_id=str(body.get("relay_id") or existing.get("claimed_by") or "relay"),
                project_ids=[existing["project_id"]],
                relay_ok=relay_ok if isinstance(relay_ok, bool) else True,
                sending_enabled=sending_enabled if isinstance(sending_enabled, bool) else None,
                last_error=body.get("error"),
            )
        return HttpResponse(200, {"notification": settled})

    def _handle_reconcile_operator_notification(self, params, raw_body, headers, query) -> HttpResponse:
        principal = self._authenticate_notify_relay(headers, allow_scoped_list=True)
        nid = params["nid"]
        existing = self.notifications.get(nid)
        if self.auth is not None and "*" not in principal.projects and existing["project_id"] not in principal.projects:
            raise AuthorizationError(f"not authorized for project '{existing['project_id']}'")
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        settled = self.notifications.reconcile(
            nid,
            outcome=str(body.get("outcome") or ""),
            external_id=body.get("external_id"),
            provider_id=body.get("provider_id"),
            http_status=body.get("http_status"),
            error=body.get("error"),
        )
        return HttpResponse(200, {"notification": settled})


    def _handle_test_operator_notification(self, params, raw_body, headers, query) -> HttpResponse:
        body = self._parse_json(raw_body)  # type: ignore[attr-defined]
        pid = str(body.get("project_id") or query.get("project_id") or "").strip()
        if not pid:
            raise ValidationError("project_id is required")
        actor = self._authorize_ui_browser(headers, "projects:write", pid)  # type: ignore[attr-defined]
        proj = self.projects.get(pid)
        dry_run = bool(body.get("dry_run", False))
        headline = str(body.get("headline") or "DCP 通知链路测试").strip()
        payload = {
            "reason": str(body.get("reason") or "操作员主动发起的操作员通知连通性验证通知。").strip(),
            "triggered_by": actor,
        }
        if dry_run:
            cfg = resolve_operator_notify_config(proj.spec.config)
            subject, text_body = format_operator_notification_email(
                project_id=pid,
                event_kind="test",
                headline=headline,
                payload=payload,
                taskboard_base_url=cfg["taskboard_base_url"],
            )
            if body.get("settings_action") is True or headers.get("x-dcp-proxy-user"):
                return HttpResponse(200, {"dry_run": True, "subject": subject, "text": text_body})
            return HttpResponse(200, {"dry_run": True, "subject": subject, "text": text_body, "config": cfg})
        res = self.notifications.enqueue(
            proj.spec,
            event_kind="test",
            dedupe_key=f"test:{pid}:{actor}",
            headline=headline,
            payload=payload,
            force=True,
        )
        if body.get("settings_action") is True or headers.get("x-dcp-proxy-user"):
            return HttpResponse(201, {"queued": res.get("queued", False), "reason": res.get("reason")})
        return HttpResponse(201, res)
