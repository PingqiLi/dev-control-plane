"""Hardened bounded HTTP server with socket timeouts, connection caps & graceful drain.

Fixes all v2 adversarial findings:
- Sets per-socket read/write timeout (`timeout=15.0`) to defeat Slowloris hangs.
- Caps concurrent active connections via `BoundedSemaphore` (returns 503 when saturated).
- Rejects `Transfer-Encoding` (501) and duplicate `Content-Length` headers (400).
- Verifies full `Content-Length` read (rejects truncated bodies with 400).
- Registers accepted sockets with the shared shutdown deadline before starting request threads.
"""

from __future__ import annotations

import gzip
import ipaddress
import json
import logging
import socket
import threading
from functools import cached_property
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..core.errors import ValidationError
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .app import ControlPlaneApp
from .observability import dispatch_observed
from .responses import HttpResponse
from .proxy_access import is_loopback_host

MAX_REQUEST_BYTES = 1024 * 1024  # 1 MiB cap
_DEFAULT_MAX_CONNECTIONS = 64
_BUSY_BODY = b'{"error":"unavailable","message":"server connection limit reached"}'
_BUSY_RESPONSE = (
    b"HTTP/1.1 503 Service Unavailable\r\n"
    b"Content-Type: application/json; charset=utf-8\r\n"
    b"Cache-Control: no-store\r\n"
    b"Connection: close\r\n"
    + f"Content-Length: {len(_BUSY_BODY)}\r\n\r\n".encode("ascii")
    + _BUSY_BODY
)


def parse_query(query: str, *, keep_blank_values: bool = False) -> dict[str, str]:
    return {key: ",".join(values) for key, values in parse_qs(query, keep_blank_values=keep_blank_values).items()}


def validate_http_bind(app: ControlPlaneApp, host: str) -> None:
    """Fail-closed bind guard rejecting unauthenticated or trusted-proxy non-loopback listeners."""
    proxy_access = getattr(app, "proxy_access", None)
    if proxy_access is not None and hasattr(proxy_access, "validate_bind_host"):
        proxy_access.validate_bind_host(host)
    if getattr(app, "auth", None) is None and not is_loopback_host(host):
        raise ValidationError(
            f"refusing to bind unauthenticated server to non-loopback host '{host}'; "
            "configure --auth-config or bind strictly to a loopback host (127.0.0.1, localhost, ::1)"
        )
_GZIP_MIN_BYTES = 512
_COMPRESSIBLE_PREFIXES = (
    "text/",
    "application/json",
    "application/javascript",
    "image/svg+xml",
)


def _accepts_gzip(header_value: str | None) -> bool:
    if not header_value:
        return False
    for part in header_value.split(","):
        token = part.strip().lower()
        if not token:
            continue
        name, *params = [p.strip() for p in token.split(";")]
        if name != "gzip":
            continue
        q = 1.0
        for p in params:
            if p.startswith("q="):
                try:
                    q = float(p[2:])
                except ValueError:
                    q = 0.0
        if q > 0.0:
            return True
    return False


class DCPHTTPServer(ThreadingHTTPServer):
    """Limit live connections before dispatching their request threads."""

    request_queue_size = 128
    daemon_threads = True
    lifecycle = None
    metrics = None
    allow_reuse_address = True
    max_connections = _DEFAULT_MAX_CONNECTIONS

    def __init__(self, server_address, *args, **kwargs):
        raw_host = server_address[0]
        bare_host = raw_host[1:-1] if isinstance(raw_host, str) and raw_host.startswith("[") and raw_host.endswith("]") else raw_host
        try:
            host = ipaddress.ip_address(bare_host)
        except ValueError:
            pass  # Hostnames and the wildcard retain HTTPServer's default family.
        else:
            if host.version == 6:
                self.address_family = socket.AF_INET6
                server_address = (bare_host, *server_address[1:])
        self._accept_stop = threading.Event()
        self._listener_done = threading.Event()
        self._listener_done.set()
        super().__init__(server_address, *args, **kwargs)

    def serve_forever(self, poll_interval=0.5):
        self._listener_done.clear()
        previous_timeout = self.timeout
        self.timeout = poll_interval
        try:
            while not self._accept_stop.is_set():
                self.handle_request()
        finally:
            self.timeout = previous_timeout
            self._listener_done.set()

    def stop_accepting(self, timeout=0):
        self._accept_stop.set()
        return self._listener_done.wait(timeout)

    def shutdown(self):
        self.stop_accepting()
        self._listener_done.wait()

    @cached_property
    def _connection_slots(self) -> threading.BoundedSemaphore:
        return threading.BoundedSemaphore(max(1, self.max_connections))

    def process_request(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        has_slot = self._connection_slots.acquire(blocking=False)
        if not has_slot or self._accept_stop.is_set() or (self.lifecycle is not None and not self.lifecycle.admit()):
            if has_slot:
                self._connection_slots.release()
            if self.metrics is not None:
                self.metrics.increment("http_connection_rejections")
            try:
                request.setblocking(False)
                request.sendall(_BUSY_RESPONSE)
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return

        try:
            super().process_request(request, client_address)
        except BaseException:
            if self.lifecycle is not None:
                self.lifecycle.finished()
            self._connection_slots.release()
            self.shutdown_request(request)
            # ThreadingMixIn registers the thread before start(). An unstarted
            # thread cannot be joined by server_close().
            if "_threads" in vars(self):
                self._threads.reap()
            raise

    def process_request_thread(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            if self.lifecycle is not None:
                self.lifecycle.finished()
            self._connection_slots.release()


def create_http_server(
    app: ControlPlaneApp,
    *,
    host: str = "127.0.0.1",
    port: int = 8780,
    max_connections: int = _DEFAULT_MAX_CONNECTIONS,
    socket_timeout: float = 15.0,
    access_logger: logging.Logger | None = None,
) -> ThreadingHTTPServer:
    validate_http_bind(app, host)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = socket_timeout

        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(socket_timeout)

        def _handle(self, method: str) -> None:
            try:
                # Reject Transfer-Encoding (chunked smuggling / framing mismatch)
                if self.headers.get("Transfer-Encoding") is not None:
                    self._write_json(501, {"error": "unsupported", "message": "Transfer-Encoding is not supported"})
                    return
                cl_values = self.headers.get_all("Content-Length") or []
                if len(cl_values) > 1:
                    self._write_json(400, {"error": "validation_error", "message": "duplicate Content-Length"})
                    return
                length_raw = cl_values[0] if cl_values else "0"
                try:
                    length = int(length_raw)
                except ValueError:
                    self._write_json(400, {"error": "validation_error", "message": "invalid Content-Length"})
                    return
                if length < 0 or length > MAX_REQUEST_BYTES:
                    self._write_json(413, {"error": "payload_too_large", "message": "request body exceeds 1 MiB"})
                    return
                raw = self.rfile.read(length) if length > 0 else b""
                if len(raw) != length:
                    self._write_json(400, {"error": "validation_error", "message": "truncated request body"})
                    return

                split = urlsplit(self.path)
                query = parse_query(split.query, keep_blank_values=split.path.endswith("/tasks/next"))
                hdrs: dict[str, str] = {}
                for k, v in self.headers.items():
                    lk = k.lower()
                    if lk in hdrs and lk in {"authorization", "host", "origin", app.proxy_access.identity_header.lower()}:
                        self._write_json(400, {"error": "validation_error", "message": f"duplicate {k} header"})
                        return
                    hdrs[lk] = v
                client_host = self.client_address[0] if self.client_address else None
                resp = app.dispatch(method, split.path, raw_body=raw, headers=hdrs, query=query,
                                    client_host=client_host, access_logger=access_logger)
                self._write_response(resp, head_only=(method == "HEAD"))
            except TimeoutError:
                self._write_json(408, {"error": "timeout", "message": "request read timed out"})

        def _write_response(self, resp: Any, *, head_only: bool = False) -> None:
            if resp.raw_bytes is not None:
                data = resp.raw_bytes
            else:
                data = json.dumps(resp.body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            extra_headers = dict(resp.headers or {})
            extra_lower = {k.lower() for k in extra_headers}
            use_gzip = (
                len(data) >= _GZIP_MIN_BYTES
                and "content-encoding" not in extra_lower
                and str(resp.content_type or "").lower().startswith(_COMPRESSIBLE_PREFIXES)
                and _accepts_gzip(self.headers.get("Accept-Encoding"))
            )
            if use_gzip:
                data = gzip.compress(data, compresslevel=6)
            self.send_response(resp.status)
            self.send_header("Content-Type", resp.content_type)
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
                if "vary" not in extra_lower:
                    self.send_header("Vary", "Accept-Encoding")
            if resp.status != 304 and not (head_only and not data):
                self.send_header("Content-Length", str(len(data)))
            if "cache-control" not in extra_lower:
                self.send_header("Cache-Control", "no-store")
            for hk, hv in extra_headers.items():
                self.send_header(hk, hv)
            self.send_header("Connection", "close")
            self.end_headers()
            if not head_only and data:
                self.wfile.write(data)
            self.close_connection = True

        def _write_json(self, status: int, body: dict[str, Any]) -> None:
            response = dispatch_observed(lambda _: HttpResponse(status, body), self.command,
                                         {"x-request-id": self.headers.get("x-request-id", "")}, app.metrics,
                                         logger=access_logger)
            self._write_response(response, head_only=self.command == "HEAD")

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_HEAD(self) -> None:  # noqa: N802
            self._handle("HEAD")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

        def do_PATCH(self) -> None:  # noqa: N802
            self._handle("PATCH")

        def do_DELETE(self) -> None:  # noqa: N802
            self._handle("DELETE")

        def log_message(self, format: str, *args: Any) -> None:
            # dispatch_observed records the route template and never logs raw query parameters.
            pass

    server = DCPHTTPServer((host, port), Handler)
    server.lifecycle = app.lifecycle
    server.metrics = app.metrics
    server.max_connections = max_connections
    return server
