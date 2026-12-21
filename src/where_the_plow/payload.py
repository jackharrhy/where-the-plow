"""Pre-serialized, pre-compressed JSON responses for hot endpoints.

Every open tab polls /vehicles and most visitors load the same 24h /coverage
window, so serializing and gzipping once per data change (instead of once per
request) keeps CPU flat as traffic grows.
"""

import gzip
import hashlib
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Request, Response


@dataclass(frozen=True)
class Payload:
    body: bytes
    gzipped: bytes
    etag: str

    @classmethod
    def from_obj(cls, obj) -> "Payload":
        body = json.dumps(obj, separators=(",", ":")).encode()
        digest = hashlib.blake2b(body, digest_size=8).hexdigest()
        return cls(body=body, gzipped=gzip.compress(body, 6), etag=f'"{digest}"')

    @property
    def size(self) -> int:
        return len(self.body) + len(self.gzipped)

    def response(self, request: Request, cache_control: str) -> Response:
        headers = {
            "ETag": self.etag,
            "Cache-Control": cache_control,
            "Vary": "Accept-Encoding",
        }
        if self.etag in request.headers.get("if-none-match", ""):
            return Response(status_code=304, headers=headers)
        if "gzip" in request.headers.get("accept-encoding", ""):
            headers["Content-Encoding"] = "gzip"
            body = self.gzipped
        else:
            body = self.body
        return Response(body, media_type="application/json", headers=headers)


class PayloadCache:
    """Size-bounded LRU of payloads with a TTL, building each key only once at a time."""

    def __init__(self, max_bytes: int):
        self.max_bytes = max_bytes
        self._entries: OrderedDict[str, tuple[float, Payload]] = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()
        self._building: dict[str, threading.Lock] = {}

    def _lookup(self, key: str) -> Payload | None:
        hit = self._entries.get(key)
        if hit is None:
            return None
        expires_at, payload = hit
        if time.monotonic() >= expires_at:
            self._remove(key)
            return None
        self._entries.move_to_end(key)
        return payload

    def _remove(self, key: str) -> None:
        _, payload = self._entries.pop(key)
        self._bytes -= payload.size

    def get_or_build(
        self, key: str, ttl_seconds: float, build: Callable[[], Payload]
    ) -> Payload:
        with self._lock:
            payload = self._lookup(key)
            if payload is not None:
                return payload
            key_lock = self._building.setdefault(key, threading.Lock())

        with key_lock:
            with self._lock:
                payload = self._lookup(key)
                if payload is not None:
                    return payload
            try:
                payload = build()
            finally:
                with self._lock:
                    self._building.pop(key, None)

        with self._lock:
            if key in self._entries:
                self._remove(key)
            if payload.size <= self.max_bytes:
                self._entries[key] = (time.monotonic() + ttl_seconds, payload)
                self._bytes += payload.size
                while self._bytes > self.max_bytes:
                    self._remove(next(iter(self._entries)))
        return payload

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._bytes = 0
