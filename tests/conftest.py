"""Test setup: a throwaway `tenantgate_test` database and Redis db 15.

Needs the compose services running:  docker compose up -d db redis
"""

import os
import uuid
from dataclasses import dataclass

# Must be set before anything imports app.config.
PG_HOST = os.getenv("TEST_PG_HOST", "localhost:5433")
os.environ.update(
    DATABASE_URL=f"postgresql://tenantgate_app:app_password@{PG_HOST}/tenantgate_test",
    DATABASE_ADMIN_URL=f"postgresql://postgres:postgres@{PG_HOST}/tenantgate_test",
    APP_DB_PASSWORD="app_password",
    REDIS_URL=os.getenv("TEST_REDIS_URL", "redis://localhost:6380/15"),
    MOCK_LLM="true",
    MOCK_FAIL_MODELS="gpt-4o",
    EMBEDDING_MODEL="hash",
    EVAL_JUDGE_MODEL="",
    JWT_SECRET="test-secret-test-secret-test-secret",
    PLATFORM_ADMIN_KEY="test-platform-key",
    DEEPEVAL_TELEMETRY_OPT_OUT="YES",
)

import asyncpg  # noqa: E402
import httpx  # noqa: E402
import pytest  # noqa: E402

from app.db import close_pool, init_pool  # noqa: E402
from app.main import app  # noqa: E402
from app.migrate import migrate  # noqa: E402
from app.redis_client import close_redis, init_redis  # noqa: E402

PLATFORM = {"X-Platform-Admin-Key": "test-platform-key"}
PASSWORD = "correct-horse-battery"


@pytest.fixture(scope="session", autouse=True)
async def database():
    admin = await asyncpg.connect(f"postgresql://postgres:postgres@{PG_HOST}/postgres")
    await admin.execute("DROP DATABASE IF EXISTS tenantgate_test WITH (FORCE)")
    await admin.execute("CREATE DATABASE tenantgate_test")
    await admin.close()
    await migrate()

    await init_pool()
    r = await init_redis()
    await r.flushdb()
    yield
    await close_redis()
    await close_pool()


@pytest.fixture(scope="session")
async def client():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@dataclass
class Tenant:
    id: str
    slug: str
    email: str
    token: str

    @property
    def auth(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"}


@pytest.fixture
def make_tenant(client):
    async def _make(**overrides) -> Tenant:
        slug = f"t-{uuid.uuid4().hex[:10]}"
        body = {
            "name": f"Tenant {slug}",
            "slug": slug,
            "admin_email": f"admin@{slug}.test",
            "admin_password": PASSWORD,
            "eval_sample_rate": 0.0,
            **overrides,
        }
        r = await client.post("/platform/tenants", json=body, headers=PLATFORM)
        assert r.status_code == 201, r.text
        r2 = await client.post(
            "/auth/login", json={"tenant": slug, "email": body["admin_email"], "password": PASSWORD}
        )
        assert r2.status_code == 200, r2.text
        return Tenant(r.json()["id"], slug, body["admin_email"], r2.json()["access_token"])

    return _make


@pytest.fixture
async def app_conn():
    """A raw connection as the restricted app role (for RLS tests)."""
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    yield conn
    await conn.close()


def chat(content: str, **extra) -> dict:
    return {"messages": [{"role": "user", "content": content}], **extra}
