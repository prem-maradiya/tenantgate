"""Apply SQL migrations as the owner role and create the restricted app role.

    python -m app.migrate
"""

import asyncio
import pathlib
import sys

import asyncpg

from app.config import get_settings

MIGRATIONS_DIR = pathlib.Path(__file__).resolve().parent.parent / "migrations"
APP_ROLE = "tenantgate_app"


async def ensure_app_role(conn: asyncpg.Connection, password: str) -> None:
    exists = await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", APP_ROLE)
    quoted = "'" + password.replace("'", "''") + "'"
    if exists:
        await conn.execute(f"ALTER ROLE {APP_ROLE} WITH LOGIN PASSWORD {quoted}")
    else:
        # NOSUPERUSER + NOBYPASSRLS: this role is always subject to RLS.
        await conn.execute(
            f"CREATE ROLE {APP_ROLE} LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB "
            f"NOCREATEROLE PASSWORD {quoted}"
        )


async def migrate(admin_url: str | None = None, app_password: str | None = None) -> list[str]:
    settings = get_settings()
    conn = await asyncpg.connect(admin_url or settings.database_admin_url)
    applied: list[str] = []
    try:
        await ensure_app_role(conn, app_password or settings.app_db_password)
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {r["version"] for r in await conn.fetch("SELECT version FROM schema_migrations")}
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if path.name in done:
                continue
            async with conn.transaction():
                await conn.execute(path.read_text(encoding="utf-8"))
                await conn.execute("INSERT INTO schema_migrations (version) VALUES ($1)", path.name)
            applied.append(path.name)
    finally:
        await conn.close()
    return applied


def main() -> None:
    applied = asyncio.run(migrate())
    print("Applied:", ", ".join(applied) if applied else "nothing (up to date)")


if __name__ == "__main__":
    sys.exit(main())
