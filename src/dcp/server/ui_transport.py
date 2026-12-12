"""One bounded JSON exchange per private Unix connection. No shared session state."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import socketserver
import stat
import threading
import time

from .ui_protocol import PROTOCOL, RPCError, request_for, validate

MAX_FRAME = 32 * 1024 * 1024
TIMEOUT = 5.0


def private_root(path: Path):
    mode = path.lstat()
    if not stat.S_ISDIR(mode.st_mode) or mode.st_uid != os.geteuid() or mode.st_mode & 0o077:
        raise RPCError("UI runtime directory must be private and owned by the current user")


def encode(message):
    body = json.dumps(message, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(body) > MAX_FRAME:
        raise RPCError("render frame exceeded budget")
    return len(body).to_bytes(4, "big") + body


def _timeout(sock, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("render deadline exceeded")
    sock.settimeout(remaining)


def _read(sock, size, deadline):
    buf = bytearray()
    while len(buf) < size:
        _timeout(sock, deadline)
        chunk = sock.recv(min(65536, size - len(buf)))
        if not chunk:
            raise RPCError("incomplete render frame")
        buf.extend(chunk)
    return buf


def receive(sock, deadline):
    size = int.from_bytes(_read(sock, 4, deadline), "big")
    if not 0 < size <= MAX_FRAME:
        raise RPCError("invalid render frame size")
    packet = json.loads(_read(sock, size, deadline))
    if not isinstance(packet, dict) or type(packet.get("protocol")) is not int or packet["protocol"] != PROTOCOL:
        raise RPCError("incompatible UI protocol")
    return packet


def call(path: Path, release, method, data, *, timeout=TIMEOUT):
    """Check the renderer generation before transmitting even a filtered snapshot."""
    try:
        private_root(path.parent)
        mode = path.lstat()
        if not stat.S_ISSOCK(mode.st_mode) or mode.st_uid != os.geteuid():
            raise RPCError("unexpected UI endpoint")
        deadline = time.monotonic() + timeout
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            _timeout(sock, deadline)
            sock.connect(str(path))
            if receive(sock, deadline).get("release") != release:
                raise RPCError("UI release changed")
            packet = encode(request_for(method, data))
            _timeout(sock, deadline)
            sock.sendall(packet)
            result = receive(sock, deadline)
            if "result" not in result:
                raise RPCError("renderer declined request")
            return result["result"]
    except (OSError, ValueError, TypeError, AttributeError, RecursionError) as exc:
        raise RPCError("UI unavailable") from exc


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        deadline = time.monotonic() + TIMEOUT
        try:
            def send(**fields):
                frame = encode({"protocol": PROTOCOL, **fields})
                _timeout(self.request, deadline)
                self.request.sendall(frame)

            send(release=self.server.release)
            packet = receive(self.request, deadline)
            if set(packet) != {"protocol", "method", "data"}:
                raise RPCError("malformed render request")
            method, data = packet["method"], packet["data"]
            validate(method, data)
            send(result=self.server.render(method, data))
        except Exception:
            # Closing the connection signals fallback without leaking exceptions or input.
            return


class _Server(socketserver.ThreadingMixIn, getattr(socketserver, "UnixStreamServer", object)):
    daemon_threads = True
    request_queue_size = 16

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()


def serve(path: Path, release: str, render):
    if not hasattr(socketserver, "UnixStreamServer"):
        raise RPCError("Unix sockets required")
    private_root(path.parent)
    with _Server(str(path), _Handler) as server:
        path.chmod(0o600)
        server.release = release
        server.render = render
        server.slots = threading.BoundedSemaphore(8)
        try:
            server.serve_forever()
        finally:
            path.unlink(missing_ok=True)


def release_id(value):
    if not isinstance(value, str) or len(value) != 64 or not all(c in "0123456789abcdef" for c in value):
        raise RPCError("invalid UI release digest")
    return value


def socket_path(root, release):
    return root / (release_id(release)[:24] + ".sock")


def read_active(root):
    """Readers see one complete generation, never an in-progress switch."""
    private_root(root)
    try:
        with (root / "active.json").open("rb") as stream:
            raw = stream.read(4097)
    except FileNotFoundError:
        return {"current": None, "previous": None}
    if len(raw) > 4096:
        raise RPCError("invalid UI pointer")
    state = json.loads(raw)
    if not isinstance(state, dict) or set(state) != {"current", "previous"}:
        raise RPCError("invalid UI pointer")
    for value in state.values():
        if value is not None:
            release_id(value)
    return state
