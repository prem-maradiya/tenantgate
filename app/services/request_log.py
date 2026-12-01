from uuid import UUID

import asyncpg

from app.deps import Principal


async def log_request(
    conn: asyncpg.Connection,
    principal: Principal | None,
    *,
    model_requested: str,
    messages: list[dict],
    status: str,
    source: str = "api",
    model_used: str | None = None,
    response: str | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cost_usd: float = 0.0,
    latency_ms: int = 0,
    cache: str = "miss",
    error: str | None = None,
) -> UUID:
    return await conn.fetchval(
        """
        INSERT INTO request_logs (
            user_id, api_key_id, source, model_requested, model_used, prompt, response,
            prompt_tokens, completion_tokens, total_tokens, cost_usd, latency_ms,
            cache, status, error)
        VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9, $10, $11, $12, $13, $14, $15)
        RETURNING id
        """,
        principal.user_id if principal else None,
        principal.api_key_id if principal else None,
        source,
        model_requested,
        model_used,
        messages,
        response,
        prompt_tokens,
        completion_tokens,
        prompt_tokens + completion_tokens,
        cost_usd,
        latency_ms,
        cache,
        status,
        error,
    )
