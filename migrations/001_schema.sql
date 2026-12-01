-- TenantGate schema.
--
-- Isolation model: every tenant-owned table has a tenant_id column and a
-- Row-Level Security policy that compares it with the tenant set for the
-- current transaction (SET LOCAL app.tenant_id). The API connects as the
-- restricted role `tenantgate_app`, which owns nothing and has no BYPASSRLS,
-- so a bug in a WHERE clause can never leak another tenant's rows.

CREATE EXTENSION IF NOT EXISTS vector;

-- The tenant for the current transaction, or NULL when none is set.
-- NULLIF matters: after a SET LOCAL transaction ends, the setting reverts to ''
-- (not NULL) on that pooled connection, and ''::uuid would raise an error.
CREATE OR REPLACE FUNCTION current_tenant_id() RETURNS uuid
LANGUAGE sql STABLE AS $$
    SELECT NULLIF(current_setting('app.tenant_id', true), '')::uuid
$$;

-- ---------------------------------------------------------------- tables

CREATE TABLE tenants (
    id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name                 text NOT NULL,
    slug                 text NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9][a-z0-9-]{1,62}$'),
    rpm_limit            int  NOT NULL DEFAULT 60 CHECK (rpm_limit > 0),
    monthly_token_budget bigint NOT NULL DEFAULT 1000000 CHECK (monthly_token_budget >= 0),
    allowed_models       text[] NOT NULL DEFAULT ARRAY['gpt-4o-mini'],
    fallback_models      text[] NOT NULL DEFAULT '{}',
    eval_sample_rate     real NOT NULL DEFAULT 0.2 CHECK (eval_sample_rate BETWEEN 0 AND 1),
    created_at           timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE users (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id     uuid NOT NULL DEFAULT current_tenant_id() REFERENCES tenants(id) ON DELETE CASCADE,
    email         text NOT NULL,
    password_hash text NOT NULL,
    role          text NOT NULL DEFAULT 'member' CHECK (role IN ('admin', 'member')),
    created_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, email)
);

CREATE TABLE api_keys (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id    uuid NOT NULL DEFAULT current_tenant_id() REFERENCES tenants(id) ON DELETE CASCADE,
    name         text NOT NULL,
    prefix       text NOT NULL,
    key_hash     text NOT NULL UNIQUE,
    created_by   uuid REFERENCES users(id) ON DELETE SET NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    revoked_at   timestamptz
);

CREATE TABLE request_logs (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id         uuid NOT NULL DEFAULT current_tenant_id() REFERENCES tenants(id) ON DELETE CASCADE,
    user_id           uuid REFERENCES users(id) ON DELETE SET NULL,
    api_key_id        uuid REFERENCES api_keys(id) ON DELETE SET NULL,
    source            text NOT NULL DEFAULT 'api' CHECK (source IN ('api', 'eval')),
    model_requested   text NOT NULL,
    model_used        text,
    prompt            jsonb NOT NULL,
    response          text,
    prompt_tokens     int NOT NULL DEFAULT 0,
    completion_tokens int NOT NULL DEFAULT 0,
    total_tokens      int NOT NULL DEFAULT 0,
    cost_usd          numeric(12, 6) NOT NULL DEFAULT 0,
    latency_ms        int NOT NULL DEFAULT 0,
    cache             text NOT NULL DEFAULT 'miss' CHECK (cache IN ('miss', 'exact', 'semantic')),
    status            text NOT NULL CHECK (status IN ('ok', 'error', 'rate_limited', 'budget_exceeded')),
    error             text,
    created_at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX request_logs_tenant_time ON request_logs (tenant_id, created_at DESC);

-- Semantic cache: prompt embeddings + the answer that was returned for them.
-- 384 dims must match EMBEDDING_DIM (checked at startup).
CREATE TABLE semantic_cache (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id         uuid NOT NULL DEFAULT current_tenant_id() REFERENCES tenants(id) ON DELETE CASCADE,
    model             text NOT NULL,
    prompt_text       text NOT NULL,
    embedding         vector(384) NOT NULL,
    response          text NOT NULL,
    prompt_tokens     int NOT NULL DEFAULT 0,
    completion_tokens int NOT NULL DEFAULT 0,
    hits              int NOT NULL DEFAULT 0,
    created_at        timestamptz NOT NULL DEFAULT now(),
    last_hit_at       timestamptz
);
CREATE INDEX semantic_cache_embedding ON semantic_cache USING hnsw (embedding vector_cosine_ops);
CREATE INDEX semantic_cache_tenant_model ON semantic_cache (tenant_id, model);

CREATE TABLE eval_runs (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id    uuid NOT NULL DEFAULT current_tenant_id() REFERENCES tenants(id) ON DELETE CASCADE,
    name         text NOT NULL,
    model        text NOT NULL,
    metrics      text[] NOT NULL,
    threshold    real NOT NULL DEFAULT 0.5,
    evaluator    text NOT NULL CHECK (evaluator IN ('deepeval', 'heuristic')),
    status       text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'completed', 'failed')),
    total_cases  int NOT NULL DEFAULT 0,
    summary      jsonb NOT NULL DEFAULT '{}'::jsonb,
    error        text,
    created_by   uuid REFERENCES users(id) ON DELETE SET NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz
);
CREATE INDEX eval_runs_tenant_time ON eval_runs (tenant_id, created_at DESC);

-- One row per (case, metric). Rows come either from an eval run (run_id) or
-- from sampled live traffic (request_id).
CREATE TABLE eval_results (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL DEFAULT current_tenant_id() REFERENCES tenants(id) ON DELETE CASCADE,
    run_id          uuid REFERENCES eval_runs(id) ON DELETE CASCADE,
    request_id      uuid REFERENCES request_logs(id) ON DELETE CASCADE,
    case_index      int,
    input           text NOT NULL,
    actual_output   text NOT NULL,
    expected_output text,
    metric          text NOT NULL,
    score           real NOT NULL,
    threshold       real NOT NULL,
    passed          boolean NOT NULL,
    reason          text,
    evaluator       text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX eval_results_run ON eval_results (run_id);
CREATE INDEX eval_results_tenant_time ON eval_results (tenant_id, created_at DESC);

-- --------------------------------------------------- row-level security

-- FORCE makes the policies apply to the table owner too, so even a
-- misconfigured connection string cannot quietly skip them.
ALTER TABLE tenants        ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenants        FORCE  ROW LEVEL SECURITY;
CREATE POLICY tenant_self ON tenants
    USING (id = current_tenant_id());

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['users', 'api_keys', 'request_logs', 'semantic_cache', 'eval_runs', 'eval_results']
    LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format(
            'CREATE POLICY tenant_isolation ON %I
                 USING (tenant_id = current_tenant_id())
                 WITH CHECK (tenant_id = current_tenant_id())', t);
    END LOOP;
END $$;

-- ---------------------------------------------------------------- grants

GRANT USAGE ON SCHEMA public TO tenantgate_app;
GRANT SELECT ON tenants TO tenantgate_app;
GRANT SELECT, INSERT, UPDATE, DELETE
    ON users, api_keys, request_logs, semantic_cache, eval_runs, eval_results
    TO tenantgate_app;
GRANT EXECUTE ON FUNCTION current_tenant_id() TO tenantgate_app;
