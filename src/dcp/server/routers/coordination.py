"""HTTP routes for task mailboxes, pull deliveries and shared resource leases."""

from __future__ import annotations

import re
from functools import cached_property
from typing import Any

from ...core import (
    Authenticator, AuthorizationError, CoordinationStore, Principal, ProjectRegistry,
    ResourceConflictError, ResourceCoordinator, StateDB,
)
from ...core.dispatch_queue import DispatchQueueStore
from ...core.harness_policy import canonical_name
from ...core.schema import check_exact_keys, check_text, require
from .base import HttpResponse, Route


def _query_flag(query: dict[str, str], key: str) -> bool:
    value = query.get(key, "false")
    require(value in ("true", "false"), f"{key} must be true or false")
    return value == "true"


def _inbox_filter(query: dict[str, str], key: str) -> str | None:
    alias = f"target_{key}"
    if key in query and alias in query:
        require(query[key] == query[alias], f"{key} and {alias} must agree")
    return query.get(key, query.get(alias))


def _text_list(value: Any, key: str) -> list[str] | None:
    if value is None:
        return None
    require(isinstance(value, list), f"{key} must be an array")
    return [check_text(item, key) for item in value]


def _message_options(body: dict[str, Any]) -> dict[str, Any]:
    keys = ("kind", "from_task_id", "from_harness", "from_thread", "message_id", "ttl_seconds", "commitment",
            "from_model", "target_model", "target_host_id", "claim_token", "strict_sender")
    return {key: body[key] for key in keys if key in body}


class CoordinationRouterMixin:
    db: StateDB
    projects: ProjectRegistry
    auth: Authenticator | None

    @cached_property
    def coordination(self) -> CoordinationStore:
        return CoordinationStore(self.db)

    @cached_property
    def resources(self) -> ResourceCoordinator:
        return ResourceCoordinator(self.db)

    @cached_property
    def dispatch_queue(self) -> DispatchQueueStore:
        return DispatchQueueStore(self.db)

    def coordination_routes(self) -> list[Route]:
        messages = r"^/v1/projects/(?P<pid>[^/]+)/messages"
        message = messages + r"/(?P<mid>[^/]+)"
        deliveries = r"^/v1/coordination/deliveries"
        resources = r"^/v1/projects/(?P<pid>[^/]+)/resources"
        resource = resources + r"/(?P<rkey>[^/]+)"
        dispatches = r"^/v1/projects/(?P<pid>[^/]+)/dispatches"
        dispatch = dispatches + r"/(?P<did>[^/]+)"
        return [
            Route("POST", re.compile(dispatches + "$"), self._handle_enqueue_dispatch),
            Route("GET", re.compile(dispatches + "$"), self._handle_list_dispatches),
            Route("GET", re.compile(dispatch + "$"), self._handle_get_dispatch),
            Route("POST", re.compile(r"^/v1/coordination/dispatches/claim$"), self._handle_claim_dispatches),
            Route("POST", re.compile(dispatch + "/complete$"), self._handle_complete_dispatch),
            Route("GET", re.compile(r"^/v1/projects/(?P<pid>[^/]+)/harnesses$"), self._handle_project_harnesses),
            Route("GET", re.compile(r"^/v1/coordination/endpoints$"), self._handle_list_endpoints),
            Route("POST", re.compile(r"^/v1/coordination/endpoints/register$"), self._handle_register_endpoint),
            Route("POST", re.compile(deliveries + "/candidates$"), self._handle_candidates),
            Route("POST", re.compile(message + "/reconcile$"), self._handle_reconcile),
            Route("POST", re.compile(messages + "/consume-claim$"), self._handle_consumer_claim),
            Route("POST", re.compile(messages + "/request-release$"), self._handle_request_release),
            Route("POST", re.compile(messages + "$"), self._handle_send_message),
            Route("GET", re.compile(messages + "$"), self._handle_list_messages),
            Route("GET", re.compile(message + "$"), self._handle_read_message),
            Route("POST", re.compile(message + "/reply$"), self._handle_reply_message),
            Route("POST", re.compile(message + "/ack$"), self._handle_ack_message),
            Route("POST", re.compile(message + "/check-window$"), self._handle_check_commitment_window),
            Route("POST", re.compile(deliveries + "/claim$"), self._handle_claim_coord_deliveries),
            Route("POST", re.compile(deliveries + "/settle$"), self._handle_settle_coord_delivery),
            Route("GET", re.compile(resources + "$"), self._handle_list_resources),
            Route("POST", re.compile(resource + "/acquire$"), self._handle_acquire_resource),
            Route("POST", re.compile(resource + "/renew$"), self._handle_renew_resource),
            Route("POST", re.compile(resource + "/release$"), self._handle_release_resource),
            Route("POST", re.compile(resource + "/verify-fence$"), self._handle_verify_resource_fence),
        ]

    def _handle_enqueue_dispatch(self, params, raw_body, headers, query):
        pid = params["pid"]
        principal = self._authenticate(headers, "tasks:write", pid)
        project = self.projects.get(pid)
        body = check_exact_keys(self._parse_json(raw_body), {"target_harness", "workdir", "prompt"}, "dispatch",
                                optional={"dispatch_id", "idempotency_key", "target_model", "target_host_id",
                                          "requested_permission", "clamp_permission", "timeout_sec",
                                          "from_task_id", "from_harness", "from_thread"})
        name = check_text(body["target_harness"], "target_harness")
        body["target_harness"] = canonical_name(name, project.spec.config.get("harnesses"))
        item = self.dispatch_queue.enqueue_dispatch(pid, **body)
        if self.auth is not None and "tasks:read" not in principal.scopes:
            # A write-only replay must not become a result lookup.
            item = {k: item[k] for k in ("project_id", "dispatch_id", "state", "idempotent_replay") if k in item}
        return HttpResponse(200 if item.get("idempotent_replay") else 201, {"dispatch": item})

    def _handle_get_dispatch(self, params, raw_body, headers, query):
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)
        item = self.dispatch_queue.get_dispatch(pid, params["did"], include_output=_query_flag(query, "include_output"))
        return HttpResponse(200, {"dispatch": item})

    def _handle_list_dispatches(self, params, raw_body, headers, query):
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)
        items = self.dispatch_queue.list_dispatches(pid, state=query.get("state"),
            from_task_id=query.get("from_task_id"), limit=int(query.get("limit", 50)))
        return HttpResponse(200, {"dispatches": items})

    def _handle_claim_dispatches(self, params, raw_body, headers, query):
        principal = self._authenticate_coord_relay(headers)
        body = self._parse_json(raw_body)
        requested = _text_list(body.get("project_ids"), "project_ids")
        allowed = self._relay_claim_projects(principal, requested)
        if requested and not allowed.issuperset(requested):
            raise AuthorizationError("not authorized for requested dispatch projects")
        check_exact_keys(body, {"host_id", "harnesses"}, "dispatch claim",
                         optional={"project_ids", "worker_id", "limit", "lease_seconds"})
        items = self.dispatch_queue.claim_dispatches(sorted(allowed), host_id=body.get("host_id"),
            harnesses=_text_list(body.get("harnesses"), "harnesses"), worker_id=body.get("worker_id", principal.name),
            limit=body.get("limit", 1), lease_seconds=body.get("lease_seconds"))
        return HttpResponse(200, {"dispatches": items})

    def _handle_complete_dispatch(self, params, raw_body, headers, query):
        pid = params["pid"]
        principal = self._authenticate_coord_relay(headers)
        if pid not in self._allowed_project_ids(principal):
            raise AuthorizationError("not authorized for dispatch project")
        body = check_exact_keys(self._parse_json(raw_body), {"claim_token", "state"}, "completion",
                                optional={"ok", "effective_permission", "exit_code", "elapsed_s", "session_id",
                                          "output", "error", "permission_decisions"})
        item = self.dispatch_queue.complete_dispatch(pid, params["did"], **body)
        return HttpResponse(200, {"dispatch": item})

    def _metadata_projects(self, headers, project_id):
        try:
            principal = self._authenticate(headers, "tasks:read", allow_scoped_list=True)
        except AuthorizationError:
            principal = self._authenticate_coord_relay(headers)
        return self._allowed_project_ids(principal, project_id)

    def _handle_project_harnesses(self, params, raw_body, headers, query):
        pid = params["pid"]
        self._metadata_projects(headers, pid)
        declarations = self.projects.get(pid).spec.config.get("harnesses", {})
        keys = ("family", "model", "aliases", "session_env", "hook_format")
        return HttpResponse(200, {"harnesses": [dict(name=name, **{k: spec[k] for k in keys if k in spec})
                                               for name, spec in declarations.items()]})

    def _handle_register_endpoint(self, params, raw_body, headers, query):
        body = self._parse_json(raw_body)
        pid = check_text(body.get("project_id"), "project_id")
        principal = self._authenticate_coord_relay(headers)
        if pid not in self._allowed_project_ids(principal):
            raise AuthorizationError("not authorized for endpoint project")
        options = {k: body[k] for k in ("ttl_seconds", "model", "family", "capabilities",
                                       "runtime_state", "active_subagents", "state_updated_at", "waiting_reason")
                   if k in body}
        endpoint = self.coordination.register_endpoint(pid, host_id=body.get("host_id"), harness=body.get("harness"),
                                                      session_id=body.get("session_id"), **options)
        return HttpResponse(200, {"endpoint": endpoint})

    def _handle_list_endpoints(self, params, raw_body, headers, query):
        allowed = self._metadata_projects(headers, query.get("project_id"))
        return HttpResponse(200, {"endpoints": self.coordination.list_endpoints(sorted(allowed), host_id=query.get("host_id"))})

    def _relay_harnesses(self, project_ids, harness):
        if harness is None:
            return None
        check_text(harness, "harness", max_len=64)
        return {pid: canonical_name(harness, self.projects.get(pid).spec.config.get("harnesses"))
                for pid in project_ids}

    def _handle_candidates(self, params, raw_body, headers, query):
        principal = self._authenticate_coord_relay(headers)
        body = self._parse_json(raw_body)
        allowed = self._relay_claim_projects(principal, _text_list(body.get("project_ids"), "project_ids"))
        harnesses = self._relay_harnesses(allowed, body.get("harness"))
        return HttpResponse(200, {"sessions": self.coordination.discovery_candidates(sorted(allowed), harnesses)})

    def _handle_consumer_claim(self, params, raw_body, headers, query):
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)
        self._authenticate(headers, "tasks:write", pid)
        body = self._parse_json(raw_body)
        return HttpResponse(200, self.coordination.claim_consumer_message(
            pid, harness=body.get("harness"), model=body.get("model"), kinds=body.get("kinds"),
            host_id=body.get("host_id"), max_hops=body.get("max_hops", 3)))

    def _handle_reconcile(self, params, raw_body, headers, query):
        pid = params["pid"]
        principal = self._authenticate(headers, "tasks:write", pid)
        body = self._parse_json(raw_body)
        message = self.coordination.reconcile(pid, params["mid"], actor=principal.name,
                                              detail=body.get("detail"), outcome=body.get("outcome"))
        return HttpResponse(200, {"message": message})

    def _handle_send_message(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        principal = self._authenticate(headers, "tasks:write", pid)
        body = self._parse_json(raw_body)
        target_thread = body.get("target_thread")
        alias_thread = body.get("target_owner_thread")
        if target_thread is not None and alias_thread is not None:
            require(target_thread == alias_thread, "target_thread and target_owner_thread must agree")
        if target_thread is None:
            target_thread = alias_thread
        msg = self.coordination.send_message(
            pid,
            target_task_id=body.get("target_task_id"),
            target_thread=target_thread,
            target_harness=body.get("target_harness"),
            body=body["body"],
            from_principal=principal.name,
            subject=body.get("subject"),
            in_reply_to=body.get("in_reply_to"),
            **_message_options(body),
        )
        return HttpResponse(200 if msg.get("idempotent_replay") else 201, {"message": msg})

    def _handle_request_release(self, params, raw_body, headers, query):
        pid = params["pid"]
        principal = self._authenticate(headers, "tasks:write", pid)
        body = self._parse_json(raw_body)
        msg = self.coordination.request_release(
            pid, target_task_id=body["target_task_id"], requested_paths=body["requested_paths"],
            from_principal=principal.name, from_task_id=body.get("from_task_id"),
            from_thread=body.get("from_thread"), from_harness=body.get("from_harness"))
        return HttpResponse(201, {"message": msg})

    def _handle_list_messages(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)
        items = self.coordination.list_inbox(
            pid, task_id=query.get("task_id"), target_harness=_inbox_filter(query, "harness"),
            target_owner_thread=_inbox_filter(query, "owner_thread"), include_read=_query_flag(query, "include_read"),
            limit=int(query.get("limit", 50)),
        )
        return HttpResponse(200, {"messages": items})

    def _handle_read_message(self, params, raw_body, headers, query) -> HttpResponse:
        pid, mid = params["pid"], params["mid"]
        self._authenticate(headers, "tasks:read", pid)
        if _query_flag(query, "mark_read"):
            principal = self._authenticate(headers, "tasks:write", pid)
            msg = self.coordination.ack_message(pid, mid, actor=principal.name)
        else:
            msg = self.coordination.read_message(pid, mid)
        return HttpResponse(200, {"message": msg})

    def _handle_reply_message(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        principal = self._authenticate(headers, "tasks:write", pid)
        body = self._parse_json(raw_body)
        ack_requested = "ack_original" in body
        ack_original = body.get("ack_original", False)
        ack_out: list[bool] = []
        msg = self.coordination.reply_message(
            pid, params["mid"], from_principal=principal.name, body=body["body"],
            consumer_token=body.get("consumer_token"), ack_original=ack_original,
            _ack_out=ack_out, **_message_options(body),
        )
        response: dict[str, Any] = {"message": msg}
        if ack_requested:
            response["original_acked"] = bool(ack_out and ack_out[0])
        return HttpResponse(200 if msg.get("idempotent_replay") else 201, response)

    def _handle_ack_message(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        principal = self._authenticate(headers, "tasks:write", pid)
        msg = self.coordination.ack_message(pid, params["mid"], actor=principal.name)
        return HttpResponse(200, {"message": msg})

    def _handle_check_commitment_window(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)
        body = self._parse_json(raw_body)
        result = self.coordination.check_commitment_window(
            pid, params["mid"], min_minutes=body.get("min_minutes", 1.0),
        )
        return HttpResponse(200, result)

    def _authenticate_coord_relay(self, headers: dict[str, str]) -> Principal:
        if self.auth is None:
            return self._authenticate(headers, "tasks:write", allow_scoped_list=True)
        principal = self.auth.authenticate_header(headers.get("authorization"))
        if not principal.scopes.intersection({"tasks:write", "notify:relay"}):
            raise AuthorizationError("missing scope 'tasks:write' or 'notify:relay'")
        return principal

    def _handle_claim_coord_deliveries(self, params, raw_body, headers, query) -> HttpResponse:
        principal = self._authenticate_coord_relay(headers)
        body = self._parse_json(raw_body)
        requested = _text_list(body.get("project_ids"), "project_ids")
        allowed = self._relay_claim_projects(principal, requested)
        limit = body.get("limit", 20)
        require(type(limit) is int, "limit must be an integer")
        harnesses = self._relay_harnesses(allowed, body.get("harness"))
        sessions = body.get("local_sessions", [])
        require(isinstance(sessions, list) and all(isinstance(s, list) and len(s) == 3 and
                all(isinstance(k, str) for k in s) for s in sessions), "invalid local_sessions")
        items = self.coordination.claim_deliveries(host_id=body.get("host_id"), local_sessions=sessions,
            project_ids=sorted(allowed), project_harnesses=harnesses,
            owner_threads=_text_list(body.get("owner_threads"), "owner_threads"), limit=limit,
            lease_seconds=body.get("lease_seconds", 60.0), relay_id=body.get("relay_id", principal.name),
        )
        return HttpResponse(200, {"deliveries": items})

    def _handle_settle_coord_delivery(self, params, raw_body, headers, query) -> HttpResponse:
        principal = self._authenticate_coord_relay(headers)
        body = self._parse_json(raw_body)
        pid = check_text(body.get("project_id"), "project_id")
        if pid not in self._allowed_project_ids(principal):
            raise AuthorizationError(f"not authorized for project '{pid}'")
        receipt = self.coordination.settle_delivery(
            pid, check_text(body.get("message_id"), "message_id"), claim_token=body["claim_token"],
            outcome=body["outcome"], detail=body.get("detail"), external_ref=body.get("external_ref"),
            retryable=body.get("retryable", True),
        )
        return HttpResponse(200, {"delivery": receipt})

    def _handle_list_resources(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)
        items = self.resources.list_resources(self.projects.get(pid).spec)
        return HttpResponse(200, {"resources": items})

    def _handle_acquire_resource(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:write", pid)
        body = self._parse_json(raw_body)
        try:
            lease = self.resources.acquire(
                self.projects.get(pid).spec, params["rkey"],
                task_id=check_text(body.get("task_id"), "task_id"),
                mode=body.get("mode"), ttl_seconds=body.get("ttl_seconds"), reason=body.get("reason", ""),
            )
        except ResourceConflictError as exc:
            return HttpResponse(409, {"error": "resource_conflict", "message": str(exc), **exc.details})
        return HttpResponse(200, {"lease": lease})

    def _handle_renew_resource(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:write", pid)
        body = self._parse_json(raw_body)
        lease = self.resources.renew(
            self.projects.get(pid).spec, params["rkey"], task_id=check_text(body.get("task_id"), "task_id"),
            grant_token=body.get("grant_token"), ttl_seconds=body.get("ttl_seconds"),
        )
        return HttpResponse(200, {"lease": lease})

    def _handle_release_resource(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:write", pid)
        body = self._parse_json(raw_body)
        force = self._parse_strict_bool(body, "force", False)
        if force:
            self._authenticate(headers, "projects:write", pid)
        result = self.resources.release(
            self.projects.get(pid).spec, params["rkey"], task_id=check_text(body.get("task_id"), "task_id"),
            grant_token=body.get("grant_token"), force=force,
        )
        return HttpResponse(200, {"release": result})

    def _handle_verify_resource_fence(self, params, raw_body, headers, query) -> HttpResponse:
        pid = params["pid"]
        self._authenticate(headers, "tasks:read", pid)
        body = self._parse_json(raw_body)
        task_id = body.get("task_id")
        if task_id is not None:
            check_text(task_id, "task_id")
        result = self.resources.verify_fence(
            self.projects.get(pid).spec, params["rkey"], epoch=body["epoch"], task_id=task_id,
        )
        return HttpResponse(200, result)
