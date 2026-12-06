"""Sliding-window rate limits, shared through Redis when REDIS_URL is set.

With one web process the in-memory store is enough. Behind several workers or
servers each process would keep its own counts, so an attacker gets N times the
attempts; set REDIS_URL so every process shares one count.

If Redis becomes unreachable the limiter logs the error and falls back to the
in-memory store rather than failing every login.
"""

import logging
import os
import threading
import time
import uuid
from collections import defaultdict, deque

log = logging.getLogger(__name__)

_redis_client = None
_redis_lock = threading.Lock()
_redis_disabled_until = 0.0
REDIS_RETRY_SECONDS = 30
BACKSLASH = chr(92)
GLOB_SPECIAL = "*?[]" + BACKSLASH


def redis_url():
    return os.environ.get("REDIS_URL", "").strip()


def get_redis():
    """Shared Redis client, or None when REDIS_URL is unset or Redis is down."""
    global _redis_client
    if not redis_url() or time.monotonic() < _redis_disabled_until:
        return None
    with _redis_lock:
        if _redis_client is None:
            import redis  # imported lazily so local dev doesn't need it

            _redis_client = redis.Redis.from_url(redis_url(), socket_timeout=1, socket_connect_timeout=1)
        return _redis_client


def _redis_failed(error):
    global _redis_disabled_until
    _redis_disabled_until = time.monotonic() + REDIS_RETRY_SECONDS
    log.error("Redis rate-limit store unavailable, using in-memory limits for %ss: %s", REDIS_RETRY_SECONDS, error)


class SlidingWindowLimiter:
    """At most `limit` events per key in `window` seconds."""

    def __init__(self, name, limit, window):
        self.name, self.limit, self.window = name, limit, window
        self.events = defaultdict(deque)  # in-memory store
        self.lock = threading.Lock()

    # -- in-memory store ---------------------------------------------------------
    def _trim(self, key, now):
        queue = self.events[key]
        while queue and now - queue[0] > self.window:
            queue.popleft()
        return queue

    # -- Redis store (one sorted set per key, scored by timestamp) ---------------
    def _rkey(self, key):
        return f"worktap:rl:{self.name}:{key}"

    def _with_redis(self, action):
        client = get_redis()
        if client is None:
            return None, False
        try:
            return action(client), True
        except Exception as error:  # redis.RedisError, connection errors
            _redis_failed(error)
            return None, False

    def is_blocked(self, key):
        def check(client):
            rkey, now = self._rkey(key), time.time()
            pipe = client.pipeline()
            pipe.zremrangebyscore(rkey, "-inf", now - self.window)
            pipe.zcard(rkey)
            return pipe.execute()[1] >= self.limit

        result, used = self._with_redis(check)
        if used:
            return result
        with self.lock:
            return len(self._trim(key, time.monotonic())) >= self.limit

    def hit(self, key):
        def record(client):
            rkey, now = self._rkey(key), time.time()
            pipe = client.pipeline()
            pipe.zadd(rkey, {uuid.uuid4().hex: now})
            pipe.expire(rkey, int(self.window) + 1)
            pipe.execute()

        _, used = self._with_redis(record)
        if not used:
            with self.lock:
                now = time.monotonic()
                self._trim(key, now).append(now)

    def reset(self, key):
        self._with_redis(lambda client: client.delete(self._rkey(key)))
        with self.lock:
            self.events.pop(key, None)

    def reset_matching(self, suffix):
        """Clear every key ending in `suffix` (e.g. all IPs for one account)."""
        def clear(client):
            escaped = "".join(BACKSLASH + ch if ch in GLOB_SPECIAL else ch for ch in suffix)  # glob-escape user input
            keys = list(client.scan_iter(match=self._rkey("*" + escaped), count=500))
            if keys:
                client.delete(*keys)

        self._with_redis(clear)
        with self.lock:
            for key in [key for key in self.events if key.endswith(suffix)]:
                self.events.pop(key, None)

    def clear(self):
        """Forget all events for this limiter (used by tests)."""
        self.reset_matching("")
