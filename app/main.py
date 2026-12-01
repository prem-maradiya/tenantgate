import logging
import pathlib
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.config import get_settings
from app.db import close_pool, init_pool, pool
from app.redis_client import close_redis, init_redis, redis
from app.routers import admin, auth, evals, gateway, metrics, platform

STATIC_DIR = pathlib.Path(__file__).resolve().parent / "static"
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


async def _check_embedding_dim() -> None:
    """Fail fast if EMBEDDING_DIM does not match the vector column."""
    dim = await pool().fetchval(
        "SELECT atttypmod FROM pg_attribute "
        "WHERE attrelid = 'semantic_cache'::regclass AND attname = 'embedding'"
    )
    expected = get_settings().embedding_dim
    if dim != expected:
        raise RuntimeError(f"semantic_cache.embedding is vector({dim}) but EMBEDDING_DIM={expected}")


@asynccontextmanager
async def lifespan(_: FastAPI):
    await init_pool()
    await init_redis()
    await _check_embedding_dim()
    yield
    await close_redis()
    await close_pool()


app = FastAPI(
    title="TenantGate",
    description="Multi-tenant LLM gateway with Postgres RLS isolation, Redis rate limits, "
    "pgvector semantic caching, LiteLLM routing and DeepEval quality evals.",
    version="1.0.0",
    lifespan=lifespan,
)

for r in (auth.router, platform.router, admin.router, gateway.router, evals.router, metrics.router):
    app.include_router(r)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
async def root() -> RedirectResponse:
    return RedirectResponse("/dashboard")


@app.get("/dashboard", include_in_schema=False)
async def dashboard() -> FileResponse:
    return FileResponse(STATIC_DIR / "dashboard.html")


@app.get("/healthz", tags=["ops"])
async def healthz() -> dict:
    await pool().fetchval("SELECT 1")
    await redis().ping()
    s = get_settings()
    return {"status": "ok", "mock_llm": s.mock_llm, "evaluator": s.evaluator_name,
            "embedding_model": s.embedding_model}
