"""Postgres access.

All tenant data is read and written through `tenant_tx`, which opens a
transaction and runs `SET LOCAL app.tenant_id = ...`. The RLS policies read
that setting, so queries never need (and cannot forget) a tenant filter.
`SET LOCAL` ends with the transaction, so a pooled connection never carries
one tenant's context into the next request.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

import asyncpg
from pgvector.asyncpg import register_vector

from app.config import get_settings

_pool: asyncpg.Pool | None = None


async def _init_connection(conn: asyncpg.Connection) -> None:
    await register_vector(conn)
    # jsonb <-> Python dicts/lists (asyncpg returns raw strings by default).
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def init_pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        _pool = await asyncpg.create_pool(
            get_settings().database_url, min_size=1, max_size=10, init=_init_connection
        )
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


def pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("Database pool is not initialised")
    return _pool


@asynccontextmanager
async def tenant_tx(tenant_id: UUID | str) -> AsyncIterator[asyncpg.Connection]:
    """A transaction in which RLS sees exactly one tenant."""
    async with pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(tenant_id))
            yield conn


@asynccontextmanager
async def system_conn() -> AsyncIterator[asyncpg.Connection]:
    """A connection with no tenant set: RLS shows no rows, so it is only good
    for calling the SECURITY DEFINER auth/platform functions."""
    async with pool().acquire() as conn:
        yield conn
