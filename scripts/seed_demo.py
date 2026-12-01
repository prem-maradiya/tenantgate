"""Create two demo tenants and send them realistic traffic, so the dashboard has data.

    python -m scripts.seed_demo                 # against http://127.0.0.1:8080
    python -m scripts.seed_demo --base-url http://127.0.0.1:8080

Prints the logins and API keys it creates. Safe to re-run: tenants that
already exist are reused (log in with the same demo password).
"""

import argparse
import os
import random
import sys
import time

import httpx

PLATFORM_KEY = os.getenv("PLATFORM_ADMIN_KEY", "dev-platform-admin-key")
PASSWORD = "demo-password-123"

TENANTS = [
    {
        "name": "Acme Health",
        "slug": "acme",
        "admin_email": "admin@acme.test",
        "rpm_limit": 120,
        "monthly_token_budget": 500_000,
        "allowed_models": ["gpt-4o", "gpt-4o-mini", "claude-haiku-4-5"],
        "fallback_models": ["gpt-4o-mini"],
        "eval_sample_rate": 0.5,
    },
    {
        "name": "Globex Finance",
        "slug": "globex",
        "admin_email": "admin@globex.test",
        "rpm_limit": 30,
        "monthly_token_budget": 200_000,
        "allowed_models": ["gpt-4o-mini", "claude-haiku-4-5"],
        "fallback_models": ["claude-haiku-4-5"],
        "eval_sample_rate": 0.3,
    },
]

QUESTIONS = [
    "What is row level security in Postgres?",
    "How does a sliding window rate limiter work?",
    "Explain JWT access tokens in simple words.",
    "What is a vector database used for?",
    "How do I reduce LLM API costs?",
    "What is semantic caching for LLM apps?",
    "Summarize the benefits of multi-tenant SaaS architecture.",
    "What does an LLM gateway do?",
]
PARAPHRASES = [
    "what is postgres row level security",
    "explain jwt access tokens simply",
    "semantic caching for llm apps - what is it?",
]

EVAL_CASES = [
    {
        "input": "What does RLS stand for in Postgres?",
        "expected_output": "Row Level Security, which restricts which rows each user can see.",
        "context": ["Row Level Security (RLS) in Postgres restricts which rows a role can see or modify, using policies."],
    },
    {
        "input": "What is pgvector?",
        "expected_output": "A Postgres extension for storing vectors and running similarity search.",
        "context": ["pgvector is a Postgres extension that adds a vector type and nearest-neighbour similarity search."],
    },
    {
        "input": "Why put a gateway in front of LLM providers?",
        "expected_output": "To centralise auth, rate limits, budgets, caching, fallbacks and logging.",
        "context": ["An LLM gateway centralises auth, rate limits, budgets, caching, provider fallbacks and logging."],
    },
]


def ensure_tenant(client: httpx.Client, t: dict) -> None:
    body = {**t, "admin_password": PASSWORD}
    r = client.post("/platform/tenants", json=body, headers={"X-Platform-Admin-Key": PLATFORM_KEY})
    if r.status_code == 409:
        print(f"  tenant '{t['slug']}' already exists, reusing it")
    else:
        r.raise_for_status()
        print(f"  created tenant '{t['slug']}'")


def login(client: httpx.Client, t: dict) -> str:
    r = client.post("/auth/login", json={"tenant": t["slug"], "email": t["admin_email"], "password": PASSWORD})
    r.raise_for_status()
    return r.json()["access_token"]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--requests", type=int, default=40, help="chat requests per tenant")
    args = parser.parse_args()

    with httpx.Client(base_url=args.base_url, timeout=60) as client:
        try:
            client.get("/healthz").raise_for_status()
        except httpx.HTTPError as exc:
            sys.exit(f"API not reachable at {args.base_url}: {exc}")

        print("Tenants:")
        for t in TENANTS:
            ensure_tenant(client, t)

        for t in TENANTS:
            token = login(client, t)
            auth = {"Authorization": f"Bearer {token}"}
            key = client.post("/v1/api-keys", json={"name": "seed-script"}, headers=auth).json()["key"]
            api = {"Authorization": f"Bearer {key}"}

            stats: dict[str, int] = {}
            for i in range(args.requests):
                pool = PARAPHRASES if i % 5 == 4 else QUESTIONS
                model = random.choice(t["allowed_models"])
                r = client.post(
                    "/v1/chat/completions",
                    json={"model": model, "messages": [{"role": "user", "content": random.choice(pool)}]},
                    headers=api,
                )
                label = r.json()["tenantgate"]["cache"] if r.status_code == 200 else str(r.status_code)
                stats[label] = stats.get(label, 0) + 1

            for model in t["allowed_models"][:2]:
                client.post(
                    "/v1/evals/runs",
                    json={
                        "name": f"Docs QA - {model}",
                        "model": model,
                        "metrics": ["answer_relevancy", "correctness", "faithfulness"],
                        "threshold": 0.5,
                        "cases": EVAL_CASES,
                    },
                    headers=auth,
                ).raise_for_status()

            print(f"\n{t['name']}  (tenant: {t['slug']})")
            print(f"  login:    {t['admin_email']} / {PASSWORD}")
            print(f"  API key:  {key}")
            print(f"  traffic:  {stats}")

        time.sleep(1)
        print(f"\nDashboard: {args.base_url}/dashboard")


if __name__ == "__main__":
    main()
