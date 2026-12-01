"""Usage and quality numbers for the dashboard.

Notice there is no `WHERE tenant_id = ...` anywhere in this file: every query
runs inside tenant_tx, and Row-Level Security adds the tenant filter.
"""

from typing import Literal

from fastapi import APIRouter, Depends, Query

from app.db import tenant_tx
from app.deps import Principal, get_principal
from app.services import budget
from app.services.tenants import get_tenant

router = APIRouter(prefix="/v1", tags=["metrics"])

Days = Query(7, ge=1, le=90)


def _f(v) -> float | None:
    return None if v is None else round(float(v), 6)


@router.get("/metrics/summary")
async def summary(days: int = Days, p: Principal = Depends(get_principal)) -> dict:
    async with tenant_tx(p.tenant_id) as conn:
        tenant = await get_tenant(conn)
        used = await budget.used_tokens(conn, p.tenant_id)
        r = await conn.fetchrow(
            """
            SELECT count(*)                                              AS requests,
                   count(*) FILTER (WHERE status = 'ok')                 AS ok,
                   count(*) FILTER (WHERE status = 'error')              AS errors,
                   count(*) FILTER (WHERE status = 'rate_limited')       AS rate_limited,
                   count(*) FILTER (WHERE status = 'budget_exceeded')    AS budget_exceeded,
                   count(*) FILTER (WHERE cache <> 'miss')               AS cache_hits,
                   COALESCE(sum(total_tokens) FILTER (WHERE status = 'ok' AND cache = 'miss'), 0) AS tokens,
                   COALESCE(sum(total_tokens) FILTER (WHERE cache <> 'miss'), 0) AS tokens_saved,
                   COALESCE(sum(cost_usd), 0)                            AS cost_usd,
                   avg(latency_ms) FILTER (WHERE status = 'ok')          AS avg_latency_ms,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)
                       FILTER (WHERE status = 'ok')                      AS p95_latency_ms
            FROM request_logs
            WHERE source = 'api' AND created_at >= now() - make_interval(days => $1)
            """,
            days,
        )
        e = await conn.fetchrow(
            """
            SELECT count(*) AS n, avg(score) AS avg_score, avg(passed::int) AS pass_rate
            FROM eval_results
            WHERE run_id IS NULL AND created_at >= now() - make_interval(days => $1)
            """,
            days,
        )
    ok = r["ok"] or 0
    return {
        "days": days,
        "tenant": {"name": tenant["name"], "slug": tenant["slug"]},
        "requests": r["requests"],
        "ok": ok,
        "errors": r["errors"],
        "rate_limited": r["rate_limited"],
        "budget_exceeded": r["budget_exceeded"],
        "cache_hits": r["cache_hits"],
        "cache_hit_rate": _f(r["cache_hits"] / ok) if ok else None,
        "tokens": r["tokens"],
        "tokens_saved": r["tokens_saved"],
        "cost_usd": _f(r["cost_usd"]),
        "avg_latency_ms": _f(r["avg_latency_ms"]),
        "p95_latency_ms": _f(r["p95_latency_ms"]),
        "budget": {
            "monthly_token_budget": tenant["monthly_token_budget"],
            "used_this_month": used,
            "used_fraction": _f(used / tenant["monthly_token_budget"]) if tenant["monthly_token_budget"] else None,
        },
        "limits": {"rpm_limit": tenant["rpm_limit"], "allowed_models": tenant["allowed_models"],
                   "fallback_models": tenant["fallback_models"]},
        "live_evals": {"count": e["n"], "avg_score": _f(e["avg_score"]), "pass_rate": _f(e["pass_rate"])},
    }


@router.get("/metrics/timeseries")
async def timeseries(
    days: int = Days,
    bucket: Literal["hour", "day"] = "hour",
    p: Principal = Depends(get_principal),
) -> list[dict]:
    async with tenant_tx(p.tenant_id) as conn:
        rows = await conn.fetch(
            """
            SELECT date_trunc($2, created_at)                                 AS bucket,
                   count(*) FILTER (WHERE status = 'ok' AND cache = 'miss')    AS model_calls,
                   count(*) FILTER (WHERE status = 'ok' AND cache <> 'miss')   AS cache_hits,
                   count(*) FILTER (WHERE status <> 'ok')                      AS rejected,
                   COALESCE(sum(total_tokens) FILTER (WHERE status = 'ok' AND cache = 'miss'), 0) AS tokens,
                   COALESCE(sum(cost_usd), 0)                                  AS cost_usd,
                   avg(latency_ms) FILTER (WHERE status = 'ok')                AS avg_latency_ms
            FROM request_logs
            WHERE source = 'api' AND created_at >= now() - make_interval(days => $1)
            GROUP BY 1 ORDER BY 1
            """,
            days, bucket,
        )
    return [
        {**dict(r), "cost_usd": _f(r["cost_usd"]), "avg_latency_ms": _f(r["avg_latency_ms"])}
        for r in rows
    ]


@router.get("/metrics/models")
async def by_model(days: int = Days, p: Principal = Depends(get_principal)) -> list[dict]:
    async with tenant_tx(p.tenant_id) as conn:
        rows = await conn.fetch(
            """
            SELECT r.model_used                                   AS model,
                   count(*)                                       AS requests,
                   count(*) FILTER (WHERE r.cache <> 'miss')      AS cache_hits,
                   COALESCE(sum(r.total_tokens) FILTER (WHERE r.cache = 'miss'), 0) AS tokens,
                   COALESCE(sum(r.cost_usd), 0)                   AS cost_usd,
                   avg(r.latency_ms) FILTER (WHERE r.cache = 'miss') AS avg_model_latency_ms,
                   avg(e.score)                                   AS live_eval_score
            FROM request_logs r
            LEFT JOIN eval_results e ON e.request_id = r.id AND e.run_id IS NULL
            WHERE r.source = 'api' AND r.status = 'ok'
              AND r.created_at >= now() - make_interval(days => $1)
            GROUP BY 1 ORDER BY requests DESC
            """,
            days,
        )
    return [
        {**dict(r), "cost_usd": _f(r["cost_usd"]),
         "avg_model_latency_ms": _f(r["avg_model_latency_ms"]),
         "live_eval_score": _f(r["live_eval_score"])}
        for r in rows
    ]


@router.get("/requests")
async def recent_requests(
    limit: int = Query(50, ge=1, le=200), p: Principal = Depends(get_principal)
) -> list[dict]:
    async with tenant_tx(p.tenant_id) as conn:
        rows = await conn.fetch(
            """
            SELECT id, source, model_requested, model_used, status, cache, prompt_tokens,
                   completion_tokens, cost_usd, latency_ms, error, created_at,
                   (SELECT t.m->>'content'
                    FROM jsonb_array_elements(prompt) WITH ORDINALITY AS t(m, n)
                    WHERE t.m->>'role' = 'user' ORDER BY t.n DESC LIMIT 1) AS question
            FROM request_logs
            ORDER BY created_at DESC
            LIMIT $1
            """,
            limit,
        )
    return [{**dict(r), "cost_usd": _f(r["cost_usd"])} for r in rows]
