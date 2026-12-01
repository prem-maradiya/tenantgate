"""Two cache layers, both scoped to one tenant.

1. Exact cache (Redis): same model + same messages + same params -> same answer.
   Keyed by a hash that includes the tenant id, with a TTL.
2. Semantic cache (pgvector): the nearest earlier prompt for the same model,
   if its cosine similarity is above the threshold. The table has RLS, so the
   nearest-neighbour search can only ever see this tenant's prompts.
"""

import hashlib
import json
from dataclasses import dataclass
from uuid import UUID

import asyncpg
import numpy as np

from app.config import get_settings
from app.redis_client import redis


@dataclass(frozen=True)
class CachedAnswer:
    content: str
    prompt_tokens: int
    completion_tokens: int
    similarity: float = 1.0


def exact_key(tenant_id: UUID, model: str, messages: list[dict], params: dict) -> str:
    payload = json.dumps({"m": model, "msg": messages, "p": params}, sort_keys=True)
    return f"cache:{tenant_id}:{hashlib.sha256(payload.encode()).hexdigest()}"


async def exact_get(key: str) -> CachedAnswer | None:
    raw = await redis().get(key)
    if raw is None:
        return None
    d = json.loads(raw)
    return CachedAnswer(d["content"], d["prompt_tokens"], d["completion_tokens"])


async def exact_set(key: str, answer: CachedAnswer) -> None:
    await redis().set(
        key,
        json.dumps(
            {
                "content": answer.content,
                "prompt_tokens": answer.prompt_tokens,
                "completion_tokens": answer.completion_tokens,
            }
        ),
        ex=get_settings().exact_cache_ttl_seconds,
    )


def prompt_text(messages: list[dict]) -> str:
    """The text that gets embedded: the conversation turns, role-tagged.
    System prompts are matched exactly through params_key instead, so a long
    system prompt cannot drown out the user's actual question."""
    return "\n".join(f"{m['role']}: {m['content']}" for m in messages if m["role"] != "system")


def params_key(messages: list[dict], temperature: float | None, max_tokens: int | None) -> str:
    """Everything that must match *exactly* for a cached answer to be reusable."""
    system = [m["content"] for m in messages if m["role"] == "system"]
    payload = json.dumps({"t": temperature, "m": max_tokens, "s": system}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:32]


async def semantic_get(
    conn: asyncpg.Connection, model: str, embedding: np.ndarray, params: str
) -> CachedAnswer | None:
    # pgvector >= 0.8: keep scanning the HNSW graph until enough rows survive
    # the RLS/model filter, instead of returning nothing when the top
    # candidates belong to other tenants.
    await conn.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
    row = await conn.fetchrow(
        """
        SELECT id, response, prompt_tokens, completion_tokens,
               1 - (embedding <=> $1) AS similarity
        FROM semantic_cache
        WHERE model = $2 AND params_key = $3
        ORDER BY embedding <=> $1
        LIMIT 1
        """,
        embedding, model, params,
    )
    if row is None or not row["similarity"] >= get_settings().semantic_cache_threshold:
        return None
    await conn.execute(
        "UPDATE semantic_cache SET hits = hits + 1, last_hit_at = now() WHERE id = $1", row["id"]
    )
    return CachedAnswer(
        row["response"], row["prompt_tokens"], row["completion_tokens"], float(row["similarity"])
    )


async def semantic_put(
    conn: asyncpg.Connection,
    model: str,
    text: str,
    embedding: np.ndarray,
    answer: CachedAnswer,
    params: str,
) -> None:
    await conn.execute(
        """
        INSERT INTO semantic_cache (model, prompt_text, embedding, response,
                                    prompt_tokens, completion_tokens, params_key)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        """,
        model, text, embedding, answer.content, answer.prompt_tokens, answer.completion_tokens,
        params,
    )
