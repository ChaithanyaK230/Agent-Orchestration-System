"""One limit shared by every worker, counted in Redis per clock minute."""

import time

from redis import Redis


class RedisRateLimiter:
    def __init__(self, redis: Redis, name: str, limit: int):
        self._redis = redis
        self._name = name
        self._limit = limit

    def allow(self) -> bool:
        key = f"rate:{self._name}:{int(time.time() // 60)}"
        with self._redis.pipeline() as pipe:
            used, _ = pipe.incr(key).expire(key, 120).execute()
        return used <= self._limit
