import asyncpg


async def get_tenant(conn: asyncpg.Connection) -> asyncpg.Record:
    """The current tenant's row. RLS on `tenants` only ever shows one row."""
    row = await conn.fetchrow("SELECT * FROM tenants")
    if row is None:
        raise LookupError("Tenant not found")
    return row
