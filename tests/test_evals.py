from app.services.evals import _heuristic
from tests.conftest import chat

CASES = [
    {
        "input": "What does RLS stand for?",
        "expected_output": "Row Level Security",
        "context": ["RLS means Row Level Security, a Postgres feature that filters rows per role."],
    },
    {
        "input": "What is pgvector?",
        "expected_output": "A Postgres extension for vector similarity search.",
        "context": ["pgvector is a Postgres extension for vector similarity search."],
    },
]


async def test_eval_run_end_to_end(client, make_tenant):
    t = await make_tenant()
    r = await client.post(
        "/v1/evals/runs",
        json={"name": "smoke", "metrics": ["answer_relevancy", "correctness", "faithfulness"],
              "cases": CASES},
        headers=t.auth,
    )
    assert r.status_code == 202, r.text
    run_id = r.json()["id"]
    assert r.json()["evaluator"] == "heuristic"

    run = (await client.get(f"/v1/evals/runs/{run_id}", headers=t.auth)).json()
    assert run["status"] == "completed", run
    assert len(run["results"]) == 6
    assert set(run["summary"]["metrics"]) == {"answer_relevancy", "correctness", "faithfulness"}
    assert run["summary"]["failed_calls"] == 0
    assert all(0 <= x["score"] <= 1 for x in run["results"])
    assert run["summary"]["total_tokens"] > 0

    runs = (await client.get("/v1/evals/runs", headers=t.auth)).json()
    assert runs[0]["id"] == run_id

    # Eval traffic is logged, but kept out of the live-traffic dashboard numbers.
    reqs = (await client.get("/v1/requests", headers=t.auth)).json()
    assert {x["source"] for x in reqs} == {"eval"}
    assert (await client.get("/v1/metrics/summary", headers=t.auth)).json()["requests"] == 0


async def test_eval_run_with_failing_model(client, make_tenant):
    t = await make_tenant(allowed_models=["gpt-4o-mini", "gpt-4o"])
    r = await client.post(
        "/v1/evals/runs", json={"name": "outage", "model": "gpt-4o", "cases": CASES[:1]}, headers=t.auth
    )
    run = (await client.get(f"/v1/evals/runs/{r.json()['id']}", headers=t.auth)).json()
    assert run["status"] == "completed"
    assert run["summary"]["failed_calls"] == 1
    assert run["results"][0]["passed"] is False


async def test_metric_requirements_are_validated(client, make_tenant):
    t = await make_tenant()
    r = await client.post(
        "/v1/evals/runs",
        json={"name": "x", "metrics": ["correctness"], "cases": [{"input": "no expected answer"}]},
        headers=t.auth,
    )
    assert r.status_code == 422
    assert "expected_output" in r.json()["detail"]


async def test_eval_runs_are_tenant_scoped(client, make_tenant):
    a, b = await make_tenant(), await make_tenant()
    r = await client.post("/v1/evals/runs", json={"name": "a-only", "cases": CASES}, headers=a.auth)
    run_id = r.json()["id"]
    assert (await client.get(f"/v1/evals/runs/{run_id}", headers=b.auth)).status_code == 404
    assert (await client.get("/v1/evals/runs", headers=b.auth)).json() == []


async def test_live_traffic_sampling(client, make_tenant):
    t = await make_tenant(eval_sample_rate=1.0)
    await client.post("/v1/chat/completions", json=chat("What is a sliding window rate limiter?"),
                      headers=t.auth)
    live = (await client.get("/v1/evals/live", headers=t.auth)).json()
    assert len(live) == 1
    assert live[0]["metric"] == "answer_relevancy"
    assert live[0]["model"] == "gpt-4o-mini"

    summary = (await client.get("/v1/metrics/summary", headers=t.auth)).json()
    assert summary["live_evals"]["count"] == 1


def test_heuristic_scores_make_sense():
    def s(metric, **kw):
        return _heuristic(metric, threshold=0.5, **{"expected": None, "context": None, **kw}).score

    assert s("answer_relevancy", input="What is pgvector?", actual="pgvector is a Postgres extension") == 1.0
    assert s("answer_relevancy", input="What is pgvector?", actual="I like trains") == 0.0
    assert s("correctness", input="q", actual="Row Level Security", expected="Row Level Security") == 1.0
    assert s("correctness", input="q", actual="bananas", expected="Row Level Security") == 0.0
    ctx = ["Paris is the capital of France"]
    assert s("faithfulness", input="q", actual="Paris is the capital", context=ctx) == 1.0
    assert s("faithfulness", input="q", actual="Berlin is the capital", context=ctx) == 0.5
