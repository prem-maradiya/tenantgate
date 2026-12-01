"""Tenant isolation, proven at the database layer.

These tests talk to Postgres directly as the app role, with no API code in
between, to show that isolation does not depend on the application getting
every WHERE clause right.
"""


import asyncpg
import pytest

from app.db import tenant_tx


async def _insert_log(conn, note: str) -> None:
    await conn.execute(
        "INSERT INTO request_logs (model_requested, prompt, status) VALUES ('m', $1::jsonb, 'ok')",
        [{"role": "user", "content": note}],
    )


async def test_tenant_sees_only_its_own_rows(make_tenant):
    a, b = await make_tenant(), await make_tenant()
    async with tenant_tx(a.id) as conn:
        await _insert_log(conn, "secret from A")
    async with tenant_tx(b.id) as conn:
        await _insert_log(conn, "secret from B")

    async with tenant_tx(b.id) as conn:
        prompts = [r["p"] for r in await conn.fetch("SELECT prompt::text AS p FROM request_logs")]
        tenants = await conn.fetch("SELECT slug FROM tenants")
        users = await conn.fetch("SELECT email FROM users")

    assert all("secret from A" not in p for p in prompts)
    assert any("secret from B" in p for p in prompts)
    assert [t["slug"] for t in tenants] == [b.slug]
    assert [u["email"] for u in users] == [b.email]


async def test_no_tenant_context_means_no_rows(make_tenant, app_conn):
    a = await make_tenant()
    async with tenant_tx(a.id) as conn:
        await _insert_log(conn, "hello")
    for table in ("tenants", "users", "api_keys", "request_logs", "semantic_cache", "eval_results"):
        assert await app_conn.fetchval(f"SELECT count(*) FROM {table}") == 0, table


async def test_cannot_insert_rows_for_another_tenant(make_tenant):
    a, b = await make_tenant(), await make_tenant()
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
        async with tenant_tx(a.id) as conn:
            await conn.execute(
                "INSERT INTO request_logs (tenant_id, model_requested, prompt, status) "
                "VALUES ($1, 'm', '[]', 'ok')",
                b.id,
            )


async def test_cannot_update_or_delete_another_tenants_rows(make_tenant):
    a, b = await make_tenant(), await make_tenant()
    async with tenant_tx(a.id) as conn:
        updated = await conn.execute("UPDATE users SET role = 'member' WHERE tenant_id = $1", b.id)
        deleted = await conn.execute("DELETE FROM users WHERE tenant_id = $1", b.id)
    assert updated == "UPDATE 0"
    assert deleted == "DELETE 0"
    async with tenant_tx(b.id) as conn:
        assert await conn.fetchval("SELECT role FROM users") == "admin"


async def test_cannot_move_a_row_to_another_tenant(make_tenant):
    a, b = await make_tenant(), await make_tenant()
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        async with tenant_tx(a.id) as conn:
            await conn.execute("UPDATE users SET tenant_id = $1", b.id)


async def test_app_role_cannot_switch_rls_off(app_conn):
    await app_conn.execute("SET row_security = off")
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
        await app_conn.fetch("SELECT * FROM users")


async def test_app_role_cannot_alter_tables(app_conn):
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await app_conn.execute("ALTER TABLE users DISABLE ROW LEVEL SECURITY")


async def test_tenant_context_ends_with_the_transaction(make_tenant, app_conn):
    a = await make_tenant()
    async with app_conn.transaction():
        await app_conn.execute("SELECT set_config('app.tenant_id', $1, true)", a.id)
        assert await app_conn.fetchval("SELECT count(*) FROM tenants") == 1
    # Same physical connection, transaction over: the context must be gone,
    # so a pooled connection never hands one tenant's context to the next request.
    assert await app_conn.fetchval("SELECT current_tenant_id()") is None
    assert await app_conn.fetchval("SELECT count(*) FROM tenants") == 0


async def test_semantic_cache_search_is_tenant_scoped(make_tenant):
    from app.services import cache
    from app.services.embeddings import hash_embed

    a, b = await make_tenant(), await make_tenant()
    vec = hash_embed("the quarterly revenue numbers for acme")
    async with tenant_tx(a.id) as conn:
        await cache.semantic_put(conn, "gpt-4o-mini", "q", vec, cache.CachedAnswer("A's answer", 1, 1), "p")
    async with tenant_tx(b.id) as conn:
        # Identical vector, but it belongs to tenant A: B's nearest-neighbour search can't see it.
        assert await cache.semantic_get(conn, "gpt-4o-mini", vec, "p") is None
    async with tenant_tx(a.id) as conn:
        hit = await cache.semantic_get(conn, "gpt-4o-mini", vec, "p")
    assert hit is not None and hit.content == "A's answer"
