"""Redis read-through cache with fail-open fallback and deterministic write invalidation."""

from __future__ import annotations

import json
from typing import Any

import redis


class ResilientRedisCache:
    def __init__(self, redis_url: str, ttl_seconds: int = 30) -> None:
        self.redis_url = redis_url
        self.ttl_seconds = ttl_seconds
        self._client = redis.Redis.from_url(
            redis_url,
            decode_responses=True,
            socket_connect_timeout=0.5,
            socket_timeout=0.5,
        )

    def ping(self) -> bool:
        try:
            return bool(self._client.ping())
        except Exception:
            return False

    def get_json(self, key: str) -> tuple[dict[str, Any] | None, str]:
        """Return (payload, status) where status in {'hit', 'miss', 'fallback_error'}."""
        try:
            raw = self._client.get(key)
            if raw is None:
                return None, "miss"
            return json.loads(raw), "hit"
        except Exception:
            return None, "fallback_error"

    def set_json(self, key: str, payload: dict[str, Any]) -> bool:
        try:
            self._client.setex(key, self.ttl_seconds, json.dumps(payload))
            return True
        except Exception:
            return False

    def invalidate(self, *keys: str) -> bool:
        if not keys:
            return True
        try:
            self._client.delete(*keys)
            return True
        except Exception:
            return False
