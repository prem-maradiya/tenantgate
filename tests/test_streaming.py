import json

from tests.conftest import chat


async def _stream(client, headers, body) -> tuple[list[dict], str]:
    """Send a streaming request and return (chunks, full_text)."""
    async with client.stream("POST", "/v1/chat/completions", json={**body, "stream": True},
                             headers=headers) as r:
        assert r.status_code == 200, await r.aread()
        assert r.headers["content-type"].startswith("text/event-stream")
        lines = [line async for line in r.aiter_lines()]
    data = [line[6:] for line in lines if line.startswith("data: ")]
    assert data[-1] == "[DONE]"
    chunks = [json.loads(d) for d in data[:-1]]
    text = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks if c.get("choices"))
    return chunks, text


async def test_streaming_answer_arrives_in_chunks(client, make_tenant):
    t = await make_tenant()
    chunks, text = await _stream(client, t.auth, chat("What is a sliding window rate limiter?"))

    assert all(c["object"] == "chat.completion.chunk" for c in chunks)
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    assert len(chunks) > 5                       # really streamed, not one blob
    assert "sliding window rate limiter" in text
    final = chunks[-1]
    assert final["choices"][0]["finish_reason"] == "stop"
    assert final["usage"]["completion_tokens"] > 0
    assert final["tenantgate"]["cache"] == "miss"

    # The streamed answer was logged and cached like a normal one.
    again = await client.post("/v1/chat/completions", json=chat("What is a sliding window rate limiter?"),
                              headers=t.auth)
    assert again.json()["tenantgate"]["cache"] == "exact"
    assert again.json()["choices"][0]["message"]["content"] == text
    logs = (await client.get("/v1/requests", headers=t.auth)).json()
    assert [x["status"] for x in logs] == ["ok", "ok"]


async def test_cached_answers_stream_too(client, make_tenant):
    t = await make_tenant()
    first = await client.post("/v1/chat/completions", json=chat("Explain JWT"), headers=t.auth)
    chunks, text = await _stream(client, t.auth, chat("Explain JWT"))
    assert chunks[-1]["tenantgate"]["cache"] == "exact"
    assert text == first.json()["choices"][0]["message"]["content"]


async def test_streaming_fails_over_before_the_first_word(client, make_tenant):
    t = await make_tenant(allowed_models=["gpt-4o", "gpt-4o-mini"], fallback_models=["gpt-4o-mini"])
    chunks, text = await _stream(client, t.auth, chat("hello", model="gpt-4o"))
    assert chunks[-1]["model"] == "gpt-4o-mini"
    assert chunks[-1]["tenantgate"]["fallback_used"] is True
    assert "gpt-4o-mini" in text


async def test_streaming_with_every_model_down_is_a_clean_502(client, make_tenant):
    t = await make_tenant(allowed_models=["gpt-4o"])
    r = await client.post("/v1/chat/completions", json=chat("hello", stream=True), headers=t.auth)
    assert r.status_code == 502
    s = (await client.get("/v1/metrics/summary", headers=t.auth)).json()
    assert s["budget"]["used_this_month"] == 0


async def test_streaming_respects_rate_limits(client, make_tenant):
    t = await make_tenant(rpm_limit=1)
    await _stream(client, t.auth, chat("one"))
    r = await client.post("/v1/chat/completions", json=chat("two", stream=True), headers=t.auth)
    assert r.status_code == 429


async def test_streamed_answers_are_sampled_for_evals(client, make_tenant):
    t = await make_tenant(eval_sample_rate=1.0)
    await _stream(client, t.auth, chat("What is pgvector?"))
    live = (await client.get("/v1/evals/live", headers=t.auth)).json()
    assert len(live) == 1 and live[0]["metric"] == "answer_relevancy"
