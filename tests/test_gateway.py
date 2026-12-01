import asyncio

from tests.conftest import PLATFORM, chat


async def _api(client, tenant) -> dict:
    key = (await client.post("/v1/api-keys", json={"name": "test"}, headers=tenant.auth)).json()["key"]
    return {"Authorization": f"Bearer {key}"}


async def test_chat_completion_is_openai_compatible(client, make_tenant):
    t = await make_tenant()
    api = await _api(client, t)
    r = await client.post("/v1/chat/completions", json=chat("What is pgvector?"), headers=api)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["object"] == "chat.completion"
    assert body["model"] == "gpt-4o-mini"
    assert body["choices"][0]["message"]["role"] == "assistant"
    assert "pgvector" in body["choices"][0]["message"]["content"]
    assert body["usage"]["total_tokens"] > 0
    assert body["tenantgate"]["cache"] == "miss"
    assert body["tenantgate"]["cost_usd"] > 0
    assert r.headers["X-RateLimit-Limit"] == "60"
    assert r.headers["X-TenantGate-Cache"] == "miss"


async def test_exact_then_semantic_cache(client, make_tenant):
    t = await make_tenant()
    api = await _api(client, t)
    q = "What is row level security in Postgres?"

    first = (await client.post("/v1/chat/completions", json=chat(q), headers=api)).json()
    second = (await client.post("/v1/chat/completions", json=chat(q), headers=api)).json()
    paraphrase = (await client.post(
        "/v1/chat/completions", json=chat("what is postgres row level security"), headers=api)).json()
    unrelated = (await client.post(
        "/v1/chat/completions", json=chat("How do I bake sourdough bread?"), headers=api)).json()

    assert first["tenantgate"]["cache"] == "miss"
    assert second["tenantgate"]["cache"] == "exact"
    assert paraphrase["tenantgate"]["cache"] == "semantic"
    assert paraphrase["tenantgate"]["similarity"] >= 0.92
    assert unrelated["tenantgate"]["cache"] == "miss"
    assert second["choices"][0]["message"]["content"] == first["choices"][0]["message"]["content"]
    assert second["tenantgate"]["cost_usd"] == 0


async def test_cache_can_be_skipped(client, make_tenant):
    t = await make_tenant()
    api = await _api(client, t)
    for _ in range(2):
        r = await client.post("/v1/chat/completions", json=chat("hi there", cache=False), headers=api)
        assert r.json()["tenantgate"]["cache"] == "miss"


async def test_caches_are_not_shared_between_tenants(client, make_tenant):
    a, b = await make_tenant(), await make_tenant()
    q = chat("Tell me the launch plan for project nightingale")
    await client.post("/v1/chat/completions", json=q, headers=await _api(client, a))
    r = await client.post("/v1/chat/completions", json=q, headers=await _api(client, b))
    assert r.json()["tenantgate"]["cache"] == "miss"


async def test_model_allow_list(client, make_tenant):
    t = await make_tenant(allowed_models=["gpt-4o-mini"])
    r = await client.post("/v1/chat/completions", json=chat("hi", model="gpt-4o"), headers=t.auth)
    assert r.status_code == 403
    models = (await client.get("/v1/models", headers=t.auth)).json()
    assert [m["id"] for m in models["data"]] == ["gpt-4o-mini"]


async def test_rate_limit(client, make_tenant):
    t = await make_tenant(rpm_limit=3)
    api = await _api(client, t)
    codes = []
    for i in range(5):
        r = await client.post("/v1/chat/completions", json=chat(f"question {i}"), headers=api)
        codes.append(r.status_code)
    assert codes == [200, 200, 200, 429, 429]
    assert int(r.headers["Retry-After"]) >= 1
    assert r.headers["X-RateLimit-Remaining"] == "0"

    logs = (await client.get("/v1/requests", headers=t.auth)).json()
    assert sum(1 for x in logs if x["status"] == "rate_limited") == 2


async def test_rate_limits_are_per_tenant(client, make_tenant):
    a, b = await make_tenant(rpm_limit=1), await make_tenant(rpm_limit=1)
    assert (await client.post("/v1/chat/completions", json=chat("x"), headers=a.auth)).status_code == 200
    assert (await client.post("/v1/chat/completions", json=chat("y"), headers=a.auth)).status_code == 429
    assert (await client.post("/v1/chat/completions", json=chat("z"), headers=b.auth)).status_code == 200


async def test_monthly_token_budget(client, make_tenant):
    # A call reserves prompt tokens + 256 (no max_tokens given) before running.
    t = await make_tenant(monthly_token_budget=300)
    first = await client.post("/v1/chat/completions", json=chat("first"), headers=t.auth)
    second = await client.post("/v1/chat/completions", json=chat("second"), headers=t.auth)
    assert first.status_code == 200
    assert second.status_code == 402
    assert "Not enough token budget left" in second.json()["detail"]

    # A smaller max_tokens needs a smaller reservation, so it still fits.
    small = await client.post("/v1/chat/completions", json=chat("third", max_tokens=50), headers=t.auth)
    assert small.status_code == 200

    # Raising the budget (platform operator) lets traffic through again.
    await client.patch(f"/platform/tenants/{t.id}", json={"monthly_token_budget": 1_000_000}, headers=PLATFORM)
    assert (await client.post("/v1/chat/completions", json=chat("fourth"), headers=t.auth)).status_code == 200


async def test_budget_counter_is_rebuilt_from_postgres(client, make_tenant):
    from app.redis_client import redis

    t = await make_tenant(monthly_token_budget=300)
    assert (await client.post("/v1/chat/completions", json=chat("a"), headers=t.auth)).status_code == 200
    # Simulate Redis losing the counter: the budget must still hold.
    for key in [k async for k in redis().scan_iter(f"budget:{t.id}:*")]:
        await redis().delete(key)
    assert (await client.post("/v1/chat/completions", json=chat("b"), headers=t.auth)).status_code == 402


async def test_concurrent_requests_cannot_overspend_the_budget(client, make_tenant):
    budget = 100
    t = await make_tenant(monthly_token_budget=budget)
    responses = await asyncio.gather(*(
        client.post("/v1/chat/completions", json=chat(f"parallel {i}", max_tokens=40, cache=False),
                    headers=t.auth)
        for i in range(6)
    ))
    codes = sorted(r.status_code for r in responses)
    assert 200 in codes and 402 in codes
    used = (await client.get("/v1/metrics/summary", headers=t.auth)).json()["budget"]["used_this_month"]
    # Without the atomic reservation all six would pass the "used < budget" check together.
    assert used <= budget


async def test_failed_calls_give_their_reservation_back(client, make_tenant):
    t = await make_tenant(allowed_models=["gpt-4o"], monthly_token_budget=1000)
    assert (await client.post("/v1/chat/completions", json=chat("x"), headers=t.auth)).status_code == 502
    s = (await client.get("/v1/metrics/summary", headers=t.auth)).json()
    assert s["budget"]["used_this_month"] == 0


async def test_rate_limit_is_atomic_under_concurrency(client, make_tenant):
    t = await make_tenant(rpm_limit=3)
    responses = await asyncio.gather(*(
        client.post("/v1/chat/completions", json=chat(f"burst {i}"), headers=t.auth) for i in range(10)
    ))
    codes = [r.status_code for r in responses]
    assert codes.count(200) == 3 and codes.count(429) == 7


async def test_semantic_cache_respects_settings_and_system_prompt(client, make_tenant):
    t = await make_tenant()
    q = "What is row level security in Postgres?"
    paraphrase = "what is postgres row level security"
    pirate = {"role": "system", "content": "You are a pirate. Answer like one."}

    async def ask(content, **kw):
        r = await client.post("/v1/chat/completions", json=chat(content, **kw), headers=t.auth)
        return r.json()["tenantgate"]["cache"]

    assert await ask(q) == "miss"
    # Same meaning but different generation settings: reusing the answer would be wrong.
    assert await ask(paraphrase, max_tokens=5) == "miss"
    assert await ask(paraphrase, temperature=1.5) == "miss"

    # A different system prompt is a different request...
    with_system = lambda text: {"messages": [pirate, {"role": "user", "content": text}]}  # noqa: E731
    r = await client.post("/v1/chat/completions", json=with_system(q), headers=t.auth)
    assert r.json()["tenantgate"]["cache"] == "miss"
    # ...but paraphrases under the same system prompt still hit.
    r = await client.post("/v1/chat/completions", json=with_system(paraphrase), headers=t.auth)
    assert r.json()["tenantgate"]["cache"] == "semantic"


async def test_fallback_when_primary_model_is_down(client, make_tenant):
    # MOCK_FAIL_MODELS=gpt-4o in tests: gpt-4o behaves like a provider outage.
    t = await make_tenant(allowed_models=["gpt-4o", "gpt-4o-mini"], fallback_models=["gpt-4o-mini"])
    r = await client.post("/v1/chat/completions", json=chat("hello", model="gpt-4o"), headers=t.auth)
    assert r.status_code == 200
    body = r.json()
    assert body["model"] == "gpt-4o-mini"
    assert body["tenantgate"]["fallback_used"] is True
    assert "gpt-4o" in body["tenantgate"]["failed_attempts"][0]

    # Fallback answers are not cached under the primary model's name.
    again = await client.post("/v1/chat/completions", json=chat("hello", model="gpt-4o"), headers=t.auth)
    assert again.json()["tenantgate"]["cache"] == "miss"


async def test_all_models_down_returns_502(client, make_tenant):
    t = await make_tenant(allowed_models=["gpt-4o"])
    r = await client.post("/v1/chat/completions", json=chat("hello"), headers=t.auth)
    assert r.status_code == 502
    logs = (await client.get("/v1/requests", headers=t.auth)).json()
    assert logs[0]["status"] == "error"


async def test_metrics_endpoints(client, make_tenant):
    t = await make_tenant()
    for q in ["one", "two", "one"]:
        await client.post("/v1/chat/completions", json=chat(f"question {q}"), headers=t.auth)

    s = (await client.get("/v1/metrics/summary", headers=t.auth)).json()
    assert s["requests"] == 3
    assert s["cache_hits"] == 1
    assert s["tokens"] > 0 and s["tokens_saved"] > 0
    assert s["budget"]["used_this_month"] == s["tokens"]

    ts = (await client.get("/v1/metrics/timeseries?bucket=hour", headers=t.auth)).json()
    assert sum(b["model_calls"] + b["cache_hits"] for b in ts) == 3

    models = (await client.get("/v1/metrics/models", headers=t.auth)).json()
    assert models[0]["model"] == "gpt-4o-mini" and models[0]["requests"] == 3

    reqs = (await client.get("/v1/requests", headers=t.auth)).json()
    assert reqs[0]["question"] == "question one"
