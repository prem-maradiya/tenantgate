"""Per-tenant sliding-window rate limiting in Redis.

Each request adds a member to a sorted set scored by timestamp; entries older
than the window are trimmed first. The whole check-and-add runs as one Lua
script, so two API instances can never both squeeze in the last slot.
The script reads Redis's own clock, so app servers with skewed clocks agree.
"""

import uuid
from dataclasses import dataclass
from uuid import UUID

from app.redis_client import redis

WINDOW_MS = 60_000

_SLIDING_WINDOW = """
local key    = KEYS[1]
local window = tonumber(ARGV[1])
local limit  = tonumber(ARGV[2])
local member = ARGV[3]
local t      = redis.call('TIME')
local now    = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)

redis.call('ZREMRANGEBYSCORE', key, 0, now - window)
local count = redis.call('ZCARD', key)
if count >= limit then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local retry_ms = window - (now - tonumber(oldest[2]))
    return {0, count, retry_ms}
end
redis.call('ZADD', key, now, member)
redis.call('PEXPIRE', key, window)
return {1, count + 1, 0}
"""


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int
    retry_after_s: int


async def hit(tenant_id: UUID, limit_per_minute: int) -> RateLimitResult:
    allowed, count, retry_ms = await redis().eval(
        _SLIDING_WINDOW, 1, f"rl:{tenant_id}", WINDOW_MS, limit_per_minute, uuid.uuid4().hex
    )
    return RateLimitResult(
        allowed=bool(allowed),
        limit=limit_per_minute,
        remaining=max(0, limit_per_minute - int(count)),
        retry_after_s=max(1, -(-int(retry_ms) // 1000)) if not allowed else 0,
    )
