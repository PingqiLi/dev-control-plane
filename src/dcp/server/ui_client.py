"""Core-side selection and fallback. Only the external process imports release code."""
from __future__ import annotations

from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import threading
import time

from .ui.renderer import render as builtin
from .ui.static import ASSETS, PublicAsset
from .ui_protocol import RPCError
from .ui_transport import call, private_root, read_active, socket_path

_LOG = logging.getLogger(__name__)
_UNAVAILABLE = (RPCError, OSError, ValueError, TypeError, RecursionError)


def _valid(method, result, data):
    if method == "live":
        return (isinstance(result, dict)
                and result.get("project_id") == data["active_project"]["project_id"]
                and result.get("revision") == data.get("board_revision", "")
                and isinstance(result.get("counts"), dict)
                and isinstance(result.get("tasks"), list)
                and isinstance(result.get("health_html"), str))
    if not isinstance(result, str) or not result.strip():
        return False
    return method in ("compound", "detail") or result.lstrip().lower().startswith("<!doctype html>")


def _cached_asset(root, generation, name, content_type):
    directory = root / generation
    private_root(directory)
    with (directory / "versions.json").open("rb") as stream:
        versions = json.loads(stream.read(4096))
    if not isinstance(versions, dict):
        raise RPCError("invalid UI asset index")
    with (directory / name).open("rb") as stream:
        data = stream.read(16 * 1024 * 1024 + 1)
    digest = sha256(data).hexdigest()
    if len(data) > 16 * 1024 * 1024 or digest != versions.get(name):
        raise RPCError("incomplete UI asset")
    return PublicAsset(data, content_type, digest[:16])


class UIClient:
    def __init__(self, root=None):
        self.root = Path(root) if root else None
        self._slots = threading.BoundedSemaphore(8)
        self._retry_at = 0.0
        self._failed = None

    @classmethod
    def configured(cls):
        return cls(os.environ.get("DCP_UI_DIR"))

    def render(self, method, *, fallback=None, **data):
        if self.root and self._slots.acquire(blocking=False):
            current = None
            try:
                current = read_active(self.root)["current"]
                if current and (current != self._failed or time.monotonic() >= self._retry_at):
                    result = call(socket_path(self.root, current), current, method, data, timeout=2.0)
                    if not _valid(method, result, data):
                        raise RPCError("invalid UI response")
                    return result
            except _UNAVAILABLE:
                if current != self._failed or time.monotonic() >= self._retry_at:
                    _LOG.warning("UI renderer unavailable for %s, using built-in UI", method)
                self._failed, self._retry_at = current, time.monotonic() + 2
            finally:
                self._slots.release()
        return fallback(**data) if fallback else builtin(method, data)

    def asset(self, name, version=None):
        embedded = ASSETS[name]
        if not self.root or version == embedded.version:
            return embedded
        try:
            state = read_active(self.root)
        except _UNAVAILABLE:
            return embedded
        for release in (state["current"], state["previous"] if version else None):
            if not release:
                continue
            try:
                asset = _cached_asset(self.root, release, name, embedded.content_type)
            except _UNAVAILABLE:
                continue
            if version is None or version == asset.version:
                return asset
        return embedded

    def asset_url(self, name):
        return f"/ui/assets/{name}?v={self.asset(name).version}"
