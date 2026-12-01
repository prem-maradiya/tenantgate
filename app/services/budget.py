"""Monthly token budgets.

Redis holds a fast running counter per tenant per month. Postgres
(request_logs) is the source of truth: if the Redis key is missing (restart,
eviction, new month) it is rebuilt from the logs before use.

Tokens are only known after the model answers, so a model call first
*reserves* an estimate (prompt tokens + max_tokens, or a default allowance)
in one atomic Lua step: "is there room? then take it". After the answer the
reservation is settled to the real count, or released if the call failed.
Concurrent requests therefore cannot all pass the check and overspend together.
"""

from datetime import UTC, datetime
from uuid import UUID

import asyncpg

from app.redis_client import redis

KEY_TTL_SECONDS = 40 * 24 * 3600


def _month_key(tenant_id: UUID) -> str:
    return f"budget:{tenant_id}:{datetime.now(UTC):%Y%m}"


async def used_tokens(conn: asyncpg.Connection, tenant_id: UUID) -> int:
    key = _month_key(tenant_id)
    cached = await redis().get(key)
    if cached is not None:
        return int(cached)
    used = await conn.fetchval(
        # Cache hits are logged with the cached answer's token counts (that is how
        # the dashboard shows "tokens saved") but cost nothing, so skip them.
        "SELECT COALESCE(SUM(total_tokens), 0) FROM request_logs "
        "WHERE cache = 'miss' AND status = 'ok' "
        "AND created_at >= date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"
    )
    # NX: if another request rebuilt it first, keep theirs.
    await redis().set(key, int(used), ex=KEY_TTL_SECONDS, nx=True)
    return int(await redis().get(key) or used)


async def charge(tenant_id: UUID, tokens: int) -> int:
    key = _month_key(tenant_id)
    pipe = redis().pipeline()
    pipe.incrby(key, tokens)
    pipe.expire(key, KEY_TTL_SECONDS)
    total, _ = await pipe.execute()
    return int(total)


_RESERVE = """
local used   = tonumber(redis.call('GET', KEYS[1]) or '0')
local amount = tonumber(ARGV[1])
local limit  = tonumber(ARGV[2])
if used + amount > limit then
    return {0, used}
end
local total = redis.call('INCRBY', KEYS[1], amount)
redis.call('EXPIRE', KEYS[1], ARGV[3])
return {1, total}
"""


async def reserve(tenant_id: UUID, amount: int, limit: int) -> tuple[bool, int]:
    """Atomically take `amount` tokens if they fit. Returns (ok, used_before_or_after).
    Call used_tokens() first in the request so a lost counter is rebuilt."""
    ok, used = await redis().eval(_RESERVE, 1, _month_key(tenant_id), amount, limit, KEY_TTL_SECONDS)
    return bool(ok), int(used)


async def settle(tenant_id: UUID, reserved: int, actual: int) -> None:
    """Swap a reservation for the real token count (may give tokens back)."""
    if actual != reserved:
        await charge(tenant_id, actual - reserved)


async def release(tenant_id: UUID, reserved: int) -> None:
    """The call failed: give the whole reservation back."""
    await charge(tenant_id, -reserved)
