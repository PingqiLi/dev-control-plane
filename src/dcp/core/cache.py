"""Bounded immutable-content cache backed by ContentStore (TOCTOU-safe)."""

from __future__ import annotations

import threading
from collections import OrderedDict
from typing import Any

from .cas import ContentStore
from .errors import NotFoundError
from .schema import sha256_json


class ImmutableCache:
    """Two-tier (in-memory LRU + compressed CAS) cache for immutable bytes/JSON."""

    def __init__(self, cas: ContentStore, *, memory_entries: int = 256) -> None:
        self.cas = cas
        self.memory_entries = max(1, memory_entries)
        self._lock = threading.Lock()
        self._index: OrderedDict[str, str] = OrderedDict()

    @staticmethod
    def _cache_key(project_id: str, namespace: str, item_key: str) -> str:
        return sha256_json([project_id, namespace, item_key])

    def get_bytes(self, project_id: str, namespace: str, item_key: str) -> bytes | None:
        k = self._cache_key(project_id, namespace, item_key)
        with self._lock:
            digest = self._index.get(k)
            if digest is None:
                return None
            self._index.move_to_end(k)
        try:
            return self.cas.get_bytes(digest)
        except NotFoundError:
            with self._lock:
                self._index.pop(k, None)
            return None

    def put_bytes(self, project_id: str, namespace: str, item_key: str, data: bytes) -> str:
        ref = self.cas.put_bytes(data)
        k = self._cache_key(project_id, namespace, item_key)
        with self._lock:
            self._index[k] = ref.sha256
            self._index.move_to_end(k)
            while len(self._index) > self.memory_entries:
                self._index.popitem(last=False)
        return ref.sha256

    def get_json(self, project_id: str, namespace: str, item_key: str) -> Any | None:
        k = self._cache_key(project_id, namespace, item_key)
        with self._lock:
            digest = self._index.get(k)
            if digest is None:
                return None
            self._index.move_to_end(k)
        try:
            return self.cas.get_json(digest)
        except NotFoundError:
            with self._lock:
                self._index.pop(k, None)
            return None

    def put_json(self, project_id: str, namespace: str, item_key: str, value: Any) -> str:
        ref = self.cas.put_json(value)
        k = self._cache_key(project_id, namespace, item_key)
        with self._lock:
            self._index[k] = ref.sha256
            self._index.move_to_end(k)
            while len(self._index) > self.memory_entries:
                self._index.popitem(last=False)
        return ref.sha256

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"indexed_entries": len(self._index), "max_entries": self.memory_entries}
