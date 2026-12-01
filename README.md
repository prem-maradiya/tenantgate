# TenantGate

**A multi-tenant LLM gateway with an eval dashboard.** Many companies (tenants) send
their AI traffic through one OpenAI-compatible endpoint. TenantGate keeps each tenant's
data isolated at the database level, enforces per-tenant rate limits and token budgets,
caches answers by meaning, fails over between model providers, and continuously scores
answer quality.

`FastAPI` · `PostgreSQL Row-Level Security` · `Redis` · `JWT` · `pgvector` · `LiteLLM` · `DeepEval`

```
46 tests · tenant isolation proven at the database layer · streaming · runs fully offline (mock mode)
```

---

## What happens to one request

```mermaid
flowchart LR
    A[Client app<br/>API key or JWT] --> B[FastAPI<br/>/v1/chat/completions]
    B --> C{Model allowed<br/>for tenant?}
    C -->|yes| D[Redis<br/>sliding-window<br/>rate limit]
    D --> E[Redis<br/>monthly token<br/>budget]
    E --> F[Redis<br/>exact cache]
    F -->|miss| G[pgvector<br/>semantic cache]
    G -->|miss| H[LiteLLM<br/>primary model<br/>→ fallbacks]
    H --> I[(Postgres + RLS<br/>request log)]
    F -->|hit| I
    G -->|hit| I
    I --> J[Background:<br/>DeepEval score<br/>a sample]
    I --> K[Dashboard]
```

| Step | Where | What it does |
|---|---|---|
| Auth | `app/deps.py` | `Bearer tg_…` API key (SHA-256 lookup) or a JWT from `/auth/login` |
| Allow-list | `app/routers/gateway.py` | Each tenant only reaches the models it pays for |
| Rate limit | `app/services/rate_limit.py` | Per-tenant requests/minute, atomic Lua script on Redis' own clock |
| Budget | `app/services/budget.py` | Monthly token cap; worst-case tokens reserved atomically before each model call, settled after |
| Exact cache | `app/services/cache.py` | Same model + messages + params → instant answer |
| Semantic cache | `app/services/cache.py` | Nearest earlier prompt (cosine ≥ 0.92) via pgvector HNSW, same settings + system prompt only |
| Model call | `app/services/llm.py` | LiteLLM with an ordered fallback chain (e.g. `gpt-4o` → `gpt-4o-mini`); streaming or not |
| Logging | `request_logs` table | Tokens, cost, latency, cache result, status, all under RLS |
| Quality | `app/services/evals.py` | A sample of live answers is scored in the background |

## Design decisions (the interesting parts)

### 1. Tenant isolation lives in the database, not in `WHERE` clauses
Every tenant-owned table has a Row-Level Security policy:

```sql
CREATE POLICY tenant_isolation ON request_logs
    USING      (tenant_id = current_tenant_id())
    WITH CHECK (tenant_id = current_tenant_id());
```

The API connects as `tenantgate_app`, a role that **owns nothing and has no `BYPASSRLS`**.
Every request runs inside a transaction that does `SET LOCAL app.tenant_id = '<uuid>'`
(`app/db.py → tenant_tx`). Consequences:

- `app/routers/metrics.py` has **zero** `tenant_id` filters, and RLS still scopes every query.
- A forgotten filter, a SQL bug, or a hostile id in a URL returns nothing (404), not someone else's data.
- `SET LOCAL` dies with the transaction, so a pooled connection can never carry tenant A's
  context into tenant B's request (there is a test for this).
- `FORCE ROW LEVEL SECURITY` means the policies apply even to the table owner.

The few lookups that must happen *before* the tenant is known (API-key auth, login) go through
narrow `SECURITY DEFINER` functions with a pinned `search_path`
(`migrations/002_auth_functions.sql`). Each returns only the columns it needs.

### 2. The semantic cache can't leak across tenants
The cache's nearest-neighbour search runs under the same RLS policy, so tenant B's vector
search can't even see tenant A's embeddings. `hnsw.iterative_scan` (pgvector ≥ 0.8) keeps the
HNSW index useful when the RLS filter removes the top candidates.

A cached answer is only reused for a request with the **same `temperature`, `max_tokens` and
system prompt** (`params_key`). Otherwise a `max_tokens=5` request could receive a long answer,
or a "talk like a pirate" persona could leak into a normal one. The system prompt is matched
exactly and left out of the embedding, so a long system prompt can't drown out the question.

Answers produced by a **fallback** model are deliberately not cached under the primary model's
name, so a degraded answer is never replayed later as if `gpt-4o` wrote it.

### 3. Rate limiting is atomic and clock-safe
A sliding window over a Redis sorted set. Trim, count and insert run as **one Lua script**, so
two API replicas can't both take the last slot. The script reads Redis' `TIME`, so app servers
with skewed clocks still agree.

### 4. Budgets can't be overspent, even by concurrent requests
Tokens are only known after the model answers, so a plain "used < budget?" check lets ten
simultaneous requests all pass and overspend together. Instead each model call first
**reserves** its worst case (prompt tokens + `max_tokens`, or 256 by default) in one atomic Lua
step ("is there room? then take it"), then **settles** to the real count after the answer, or
**releases** it if every model failed or the client hung up mid-stream.

The counter lives in Redis; if the key is missing (restart, eviction, new month) it is rebuilt
from `SUM(total_tokens)` in Postgres, the source of truth. Cache hits are logged with their token
counts (that is how the dashboard reports *tokens saved*) but never charged.

### 5. Streaming that still fails over
`"stream": true` returns Server-Sent Events in OpenAI's `chat.completion.chunk` format, so the
OpenAI SDK's `stream=True` works unchanged. Failover to a backup model happens **before the
first word** (switching models mid-sentence is impossible), and the gateway waits for that
first chunk before answering, so "every model is down" is still a clean `502`, not a broken
stream. Cached answers stream too, and streamed answers are logged, cached, charged and sampled
for evals exactly like normal ones.

### 6. Evals: DeepEval when you have a judge, honest heuristics when you don't
- **Eval runs:** upload a dataset (`input`, `expected_output`, `context`), pick a model, and get
  per-case scores for *answer relevancy*, *correctness* (DeepEval `GEval`) and *faithfulness*.
  Run the same dataset on two models to compare them side by side.
- **Live sampling:** `eval_sample_rate` of real traffic is scored in the background after the
  response is sent, so users never wait for the judge.
- The DeepEval judge is any LiteLLM model (`EVAL_JUDGE_MODEL`). Without one, a transparent
  keyword-overlap heuristic is used. **Every score records which evaluator produced it**, so
  heuristic numbers are never passed off as LLM-judged ones.

## Quick start (Docker)

```bash
cp .env.example .env
docker compose up --build -d                # Postgres+pgvector, Redis, API on :8080
docker compose exec api python -m scripts.seed_demo --base-url http://127.0.0.1:8000
                                            # two demo tenants + traffic + eval runs
```

Open **http://127.0.0.1:8080/dashboard** and sign in with tenant `acme`,
`admin@acme.test` / `demo-password-123`. API docs are at **/docs**.

Everything runs offline by default (`MOCK_LLM=true`): LiteLLM's mock mode still exercises the
real token counting, pricing and response objects.

> Ports: Postgres is published on **5433** and Redis on **6380** so they don't clash with
> local installs. Change them with `POSTGRES_PORT`, `REDIS_PORT`, `API_PORT`.

## Local development

```bash
python -m venv .venv && .venv/Scripts/activate      # Windows (macOS/Linux: source .venv/bin/activate)
pip install -r requirements-dev.txt
docker compose up -d db redis
python -m app.migrate
uvicorn app.main:app --reload --port 8080
pytest                                              # creates and drops its own test database
```

> **Windows:** keep the project in a short path (e.g. `C:\dev\tenantgate`). Deeply nested
> paths exceed the 260-character limit and asyncpg's compiled extension fails to load.

## Using it

**Create a tenant** (platform operator):

```bash
curl -X POST http://127.0.0.1:8080/platform/tenants \
  -H "X-Platform-Admin-Key: dev-platform-admin-key" -H "Content-Type: application/json" \
  -d '{"name":"Acme","slug":"acme","admin_email":"admin@acme.test","admin_password":"change-me-please",
       "rpm_limit":60,"monthly_token_budget":1000000,
       "allowed_models":["gpt-4o","gpt-4o-mini"],"fallback_models":["gpt-4o-mini"]}'
```

**Log in, create an API key, call a model.** It's OpenAI-compatible, so the official SDK works:

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8080/v1", api_key="tg_...")
resp = client.chat.completions.create(
    model="gpt-4o-mini",
    messages=[{"role": "user", "content": "What is row level security?"}],
)
print(resp.choices[0].message.content)

for chunk in client.chat.completions.create(model="gpt-4o-mini", stream=True,
                                            messages=[{"role": "user", "content": "Hi"}]):
    print(chunk.choices[0].delta.content or "", end="")
```

Every response also carries a `tenantgate` block: `cache` (`miss`/`exact`/`semantic`),
`similarity`, `fallback_used`, `failed_attempts`, `latency_ms` and `cost_usd`. Rate-limit state
is in the `X-RateLimit-Limit` / `X-RateLimit-Remaining` headers.

| Endpoint | Who | Purpose |
|---|---|---|
| `POST /auth/login`, `GET /auth/me` | users | JWT login |
| `POST/GET/DELETE /v1/api-keys` | tenant admin | Keys are shown once, stored as hashes |
| `POST/GET /v1/users` | tenant admin | Admin / member roles |
| `POST /v1/chat/completions`, `GET /v1/models` | key or user | The gateway |
| `POST/GET /v1/evals/runs`, `GET /v1/evals/live` | users | Eval runs and live checks |
| `GET /v1/metrics/{summary,timeseries,models}`, `/v1/requests` | key or user | Dashboard data |
| `POST/GET/PATCH /platform/tenants` | platform key | Tenant lifecycle and limits |

## Real models

```env
MOCK_LLM=false
OPENAI_API_KEY=sk-...                 # and/or ANTHROPIC_API_KEY, GEMINI_API_KEY, ...
EVAL_JUDGE_MODEL=gpt-4o-mini          # score evals with DeepEval
EMBEDDING_MODEL=text-embedding-3-small  # real semantic embeddings (asked for 384 dims)
```

To demo failover in mock mode, set `MOCK_FAIL_MODELS=gpt-4o`. Requests for `gpt-4o` then fail
over to the tenant's fallback model, and the dashboard shows `gpt-4o → gpt-4o-mini`.

## Tests

`pytest` runs 46 tests against real Postgres and Redis:

- **`test_rls.py`**: talks to Postgres *directly as the app role* to prove isolation without
  the API: no cross-tenant reads, inserts, updates, deletes or row moves; no rows without a
  tenant context; the role can't turn RLS off or alter tables; the tenant context ends with the
  transaction; vector search is tenant-scoped.
- **`test_auth.py`**: login, expired / tampered / `alg=none` / wrong-issuer JWTs, API-key
  revocation, admin vs member vs API-key permissions, cross-tenant key access.
- **`test_gateway.py`**: OpenAI response shape, exact and semantic cache hits, cache isolation,
  cache matching on settings and system prompt, allow-list, rate limits (per tenant, and atomic
  under a burst of 10 concurrent requests), budgets (reservation, concurrent requests can't
  overspend, failed calls refund, Redis-loss rebuild), fallback, total outage → 502, metrics.
- **`test_streaming.py`**: chunked SSE answers, cached answers streamed, failover before the
  first word, clean 502, rate limits, eval sampling of streamed answers.
- **`test_evals.py`**: end-to-end eval runs, failing models, metric validation, tenant scoping,
  live sampling, heuristic scoring.

## Project layout

```
app/
  main.py              FastAPI app, lifespan, dashboard route
  db.py                asyncpg pool + tenant_tx (SET LOCAL app.tenant_id)
  deps.py              API-key / JWT authentication → Principal
  security.py          bcrypt, JWT, API-key generation and hashing
  routers/             auth, platform, admin, gateway, evals, metrics
  services/            rate_limit, budget, cache, embeddings, llm, evals, request_log
  static/              dashboard (vanilla JS + hand-drawn SVG charts, no CDN)
migrations/            001 schema + RLS policies, 002 SECURITY DEFINER auth functions
scripts/seed_demo.py   demo tenants and traffic
tests/                 46 tests
```

## Known limits and next steps

- Eval runs use FastAPI background tasks; a real queue (arq / Celery) would survive restarts.
- The dashboard keeps its JWT in `sessionStorage`; an httpOnly cookie plus CSRF protection is
  the production choice.
- The offline `hash` embedder matches word overlap, not meaning. Use a real embedding model for
  true paraphrase matching.
- A stream cut off by the client is refunded but not logged as a request.
- Next: per-tenant model routing rules, OpenTelemetry traces, API-key scopes, and partitioning
  `request_logs` by month.
