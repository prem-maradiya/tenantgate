"""The gateway: an OpenAI-compatible /v1/chat/completions endpoint.

Request path, in order:
  auth (JWT or API key) -> model allow-list -> rate limit (Redis)
  -> monthly budget check (Redis, rebuilt from Postgres) -> exact cache (Redis)
  -> semantic cache (pgvector) -> reserve budget -> LiteLLM with fallbacks
  -> log (Postgres, RLS) -> settle budget -> maybe sample for a quality eval

`stream: true` returns the same answer as Server-Sent Events, chunk by chunk,
in OpenAI's `chat.completion.chunk` format.
"""

import asyncio
import json
import random
import re
import time
import uuid
from dataclasses import dataclass
from uuid import UUID

import asyncpg
import numpy as np
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response, status
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from app.db import tenant_tx
from app.deps import Principal, get_principal
from app.schemas import ChatRequest
from app.services import budget, cache, llm, rate_limit
from app.services.embeddings import embed
from app.services.evals import evaluate_live_request
from app.services.request_log import log_request
from app.services.tenants import get_tenant

router = APIRouter(prefix="/v1", tags=["gateway"])


@router.get("/models")
async def list_models(p: Principal = Depends(get_principal)) -> dict:
    async with tenant_tx(p.tenant_id) as conn:
        tenant = await get_tenant(conn)
    return {
        "object": "list",
        "data": [{"id": m, "object": "model", "owned_by": "tenantgate"} for m in tenant["allowed_models"]],
    }


# --------------------------------------------------------------- shared steps

@dataclass
class Plan:
    """Everything decided before the model is called."""
    tenant: asyncpg.Record
    model: str
    messages: list[dict]
    started: float
    headers: dict[str, str]
    params: str
    exact_key: str | None = None
    embedding: np.ndarray | None = None
    cached: cache.CachedAnswer | None = None
    cache_mode: str = "miss"
    reserved: int = 0


@dataclass
class Finished:
    request_id: UUID
    answer: cache.CachedAnswer
    model_used: str
    latency_ms: int
    cost_usd: float
    eval_args: tuple | None


async def _reject(p: Principal, model: str, messages: list[dict], started: float, code: int,
                  log_status: str, detail: str, headers: dict | None = None):
    async with tenant_tx(p.tenant_id) as conn:
        await log_request(
            conn, p, model_requested=model, messages=messages, status=log_status,
            latency_ms=int((time.perf_counter() - started) * 1000), error=detail,
        )
    raise HTTPException(code, detail, headers=headers)


async def _prepare(body: ChatRequest, p: Principal) -> Plan:
    started = time.perf_counter()
    messages = [m.model_dump() for m in body.messages]

    async with tenant_tx(p.tenant_id) as conn:
        tenant = await get_tenant(conn)
        used = await budget.used_tokens(conn, p.tenant_id)

    model = body.model or tenant["allowed_models"][0]
    if model not in tenant["allowed_models"]:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"Model '{model}' is not enabled for this tenant. Allowed: {tenant['allowed_models']}",
        )

    # 1. Rate limit
    rl = await rate_limit.hit(p.tenant_id, tenant["rpm_limit"])
    headers = {"X-RateLimit-Limit": str(rl.limit), "X-RateLimit-Remaining": str(rl.remaining)}
    if not rl.allowed:
        await _reject(p, model, messages, started, status.HTTP_429_TOO_MANY_REQUESTS, "rate_limited",
                      f"Rate limit of {rl.limit} requests/minute exceeded",
                      {**headers, "Retry-After": str(rl.retry_after_s)})

    # 2. Budget already used up? (Cache hits below are still free after this.)
    limit = tenant["monthly_token_budget"]
    if used >= limit:
        await _reject(p, model, messages, started, status.HTTP_402_PAYMENT_REQUIRED, "budget_exceeded",
                      f"Monthly token budget of {limit} is used up ({used} used)")

    plan = Plan(tenant, model, messages, started, headers,
                params=cache.params_key(messages, body.temperature, body.max_tokens))

    # 3. Caches
    if body.cache:
        plan.exact_key = cache.exact_key(
            p.tenant_id, model, messages, {"temperature": body.temperature, "max_tokens": body.max_tokens}
        )
        plan.cached = await cache.exact_get(plan.exact_key)
        if plan.cached:
            plan.cache_mode = "exact"
        elif text := cache.prompt_text(messages):
            plan.embedding = await embed(text)
            async with tenant_tx(p.tenant_id) as conn:
                plan.cached = await cache.semantic_get(conn, model, plan.embedding, plan.params)
            if plan.cached:
                plan.cache_mode = "semantic"
                await cache.exact_set(plan.exact_key, plan.cached)

    # 4. A model call is coming: reserve its worst-case tokens atomically.
    if plan.cached is None:
        need = llm.estimate_tokens(model, messages, body.max_tokens)
        ok, used_now = await budget.reserve(p.tenant_id, need, limit)
        if not ok:
            await _reject(p, model, messages, started, status.HTTP_402_PAYMENT_REQUIRED, "budget_exceeded",
                          f"Not enough token budget left: this request may need up to {need} tokens "
                          f"and {max(0, limit - used_now)} are left this month. "
                          "Lower max_tokens or raise the budget.")
        plan.reserved = need
    return plan


async def _finish(body: ChatRequest, p: Principal, plan: Plan, result: llm.LLMResult | None) -> Finished:
    """Log the request, fill the caches, settle the budget, decide on eval sampling."""
    answer = plan.cached or cache.CachedAnswer(result.content, result.prompt_tokens, result.completion_tokens)
    latency_ms = int((time.perf_counter() - plan.started) * 1000)
    cost = result.cost_usd if result else 0.0
    model_used = result.model_used if result else plan.model
    # Only cache answers from the model that was asked for: a fallback answer
    # should not be served later as if the primary model wrote it.
    cacheable = result is not None and body.cache and not result.fallback_used

    async with tenant_tx(p.tenant_id) as conn:
        request_id = await log_request(
            conn, p, model_requested=plan.model, model_used=model_used, messages=plan.messages,
            response=answer.content, prompt_tokens=answer.prompt_tokens,
            completion_tokens=answer.completion_tokens, cost_usd=cost,
            latency_ms=latency_ms, cache=plan.cache_mode, status="ok",
        )
        if cacheable and plan.embedding is not None:
            await cache.semantic_put(conn, plan.model, cache.prompt_text(plan.messages),
                                     plan.embedding, answer, plan.params)
    if result:
        await budget.settle(p.tenant_id, plan.reserved, result.total_tokens)
        if cacheable:
            await cache.exact_set(plan.exact_key, answer)

    eval_args = None
    if result and random.random() < plan.tenant["eval_sample_rate"]:
        question = next((m["content"] for m in reversed(plan.messages) if m["role"] == "user"), "")
        eval_args = (p.tenant_id, request_id, question, answer.content)
    return Finished(request_id, answer, model_used, latency_ms, cost, eval_args)


def _meta(plan: Plan, fin: Finished, result: llm.LLMResult | None) -> dict:
    return {
        "request_id": fin.request_id,
        "cache": plan.cache_mode,
        "similarity": round(fin.answer.similarity, 4) if plan.cache_mode == "semantic" else None,
        "model_requested": plan.model,
        "fallback_used": bool(result and result.fallback_used),
        "failed_attempts": result.attempts if result else [],
        "latency_ms": fin.latency_ms,
        "cost_usd": fin.cost_usd,
    }


def _usage(answer: cache.CachedAnswer) -> dict:
    return {
        "prompt_tokens": answer.prompt_tokens,
        "completion_tokens": answer.completion_tokens,
        "total_tokens": answer.prompt_tokens + answer.completion_tokens,
    }


# ------------------------------------------------------------------ endpoint

@router.post("/chat/completions", response_model=None)
async def chat_completions(
    body: ChatRequest,
    response: Response,
    background: BackgroundTasks,
    p: Principal = Depends(get_principal),
) -> dict | StreamingResponse:
    plan = await _prepare(body, p)
    if body.stream:
        return await _stream(body, p, plan)

    result = None
    if plan.cached is None:
        try:
            result = await llm.chat(
                plan.model, plan.messages, fallbacks=list(plan.tenant["fallback_models"]),
                temperature=body.temperature, max_tokens=body.max_tokens,
            )
        except llm.LLMUnavailableError as exc:
            await budget.release(p.tenant_id, plan.reserved)
            await _reject(p, plan.model, plan.messages, plan.started,
                          status.HTTP_502_BAD_GATEWAY, "error", str(exc))

    fin = await _finish(body, p, plan, result)
    if fin.eval_args:
        background.add_task(evaluate_live_request, *fin.eval_args)

    response.headers.update(plan.headers)
    response.headers["X-TenantGate-Cache"] = plan.cache_mode
    return {
        "id": f"chatcmpl-{fin.request_id.hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": fin.model_used,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": fin.answer.content},
                     "finish_reason": "stop"}],
        "usage": _usage(fin.answer),
        "tenantgate": _meta(plan, fin, result),
    }


# ----------------------------------------------------------------- streaming

def _sse(obj: dict | str) -> str:
    return f"data: {obj if isinstance(obj, str) else json.dumps(obj, default=str)}\n\n"


async def _stream(body: ChatRequest, p: Principal, plan: Plan) -> StreamingResponse:
    chunk_id, created = f"chatcmpl-{uuid.uuid4().hex}", int(time.time())

    def chunk(model: str, delta: dict, finish: str | None = None, **extra) -> str:
        return _sse({"id": chunk_id, "object": "chat.completion.chunk", "created": created,
                     "model": model, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                     **extra})

    events = None
    model_used = plan.model
    if plan.cached is None:
        events = llm.chat_stream(
            plan.model, plan.messages, fallbacks=list(plan.tenant["fallback_models"]),
            temperature=body.temperature, max_tokens=body.max_tokens,
        )
        # Pull the first event *before* answering, so "every model is down"
        # is still a clean 502 instead of a broken stream.
        try:
            _, model_used = await events.__anext__()
        except llm.LLMUnavailableError as exc:
            await budget.release(p.tenant_id, plan.reserved)
            await _reject(p, plan.model, plan.messages, plan.started,
                          status.HTTP_502_BAD_GATEWAY, "error", str(exc))

    after: dict = {}

    async def body_iter():
        settled = False
        try:
            yield chunk(model_used, {"role": "assistant", "content": ""})
            result = None
            if events is None:  # cache hit: replay the stored answer in word-sized pieces
                for piece in re.findall(r"\S+\s*", plan.cached.content):
                    yield chunk(model_used, {"content": piece})
            else:
                try:
                    async for kind, value in events:
                        if kind == "delta":
                            yield chunk(model_used, {"content": value})
                        elif kind == "done":
                            result = value
                except Exception as exc:  # provider died mid-answer: we can't switch models now
                    settled = True
                    await budget.release(p.tenant_id, plan.reserved)
                    async with tenant_tx(p.tenant_id) as conn:
                        await log_request(conn, p, model_requested=plan.model, model_used=model_used,
                                          messages=plan.messages, status="error",
                                          error=f"stream interrupted: {exc}"[:500])
                    yield _sse({"error": {"message": "The model stopped responding mid-answer.",
                                          "type": "upstream_error"}})
                    yield _sse("[DONE]")
                    return
            fin = await _finish(body, p, plan, result)
            settled = True
            after["eval_args"] = fin.eval_args
            yield chunk(fin.model_used, {}, "stop", usage=_usage(fin.answer),
                        tenantgate=_meta(plan, fin, result))
            yield _sse("[DONE]")
        finally:
            if not settled and plan.reserved:
                # Client hung up before the end: hand the reservation back.
                asyncio.get_running_loop().create_task(budget.release(p.tenant_id, plan.reserved))

    async def run_after() -> None:
        if after.get("eval_args"):
            await evaluate_live_request(*after["eval_args"])

    return StreamingResponse(
        body_iter(),
        media_type="text/event-stream",
        headers={**plan.headers, "X-TenantGate-Cache": plan.cache_mode, "Cache-Control": "no-cache"},
        background=BackgroundTask(run_after),
    )
