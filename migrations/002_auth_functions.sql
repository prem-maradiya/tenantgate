-- Narrow SECURITY DEFINER functions for the few lookups that must happen
-- *before* we know the tenant (login, API-key auth) and for platform-operator
-- actions. They run as the migration owner and so skip RLS, which is why each
-- one returns only the columns it needs and pins search_path.
--
-- The app role cannot read tenants/users/api_keys across tenants directly;
-- these functions are the only doors, and each one opens exactly one way.

CREATE OR REPLACE FUNCTION auth_api_key(p_key_hash text)
RETURNS TABLE (key_id uuid, tenant_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
    SELECT k.id, k.tenant_id
    FROM api_keys k
    WHERE k.key_hash = p_key_hash
      AND k.revoked_at IS NULL
$$;

CREATE OR REPLACE FUNCTION auth_user_lookup(p_tenant_slug text, p_email text)
RETURNS TABLE (user_id uuid, tenant_id uuid, password_hash text, role text)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
    SELECT u.id, u.tenant_id, u.password_hash, u.role
    FROM users u
    JOIN tenants t ON t.id = u.tenant_id
    WHERE t.slug = p_tenant_slug
      AND lower(u.email) = lower(p_email)
$$;

-- Platform operator: create a tenant. The first admin user is inserted by the
-- API afterwards *inside* the new tenant's RLS context, like any other user.
CREATE OR REPLACE FUNCTION platform_create_tenant(
    p_name text,
    p_slug text,
    p_rpm_limit int,
    p_monthly_token_budget bigint,
    p_allowed_models text[],
    p_fallback_models text[],
    p_eval_sample_rate real
) RETURNS uuid
LANGUAGE sql VOLATILE SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
    INSERT INTO tenants (name, slug, rpm_limit, monthly_token_budget,
                         allowed_models, fallback_models, eval_sample_rate)
    VALUES (p_name, p_slug, p_rpm_limit, p_monthly_token_budget,
            p_allowed_models, p_fallback_models, p_eval_sample_rate)
    RETURNING id
$$;

CREATE OR REPLACE FUNCTION platform_list_tenants()
RETURNS SETOF tenants
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
    SELECT * FROM tenants ORDER BY created_at
$$;

CREATE OR REPLACE FUNCTION platform_update_tenant(
    p_id uuid,
    p_rpm_limit int,
    p_monthly_token_budget bigint,
    p_allowed_models text[],
    p_fallback_models text[],
    p_eval_sample_rate real
) RETURNS SETOF tenants
LANGUAGE sql VOLATILE SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
    UPDATE tenants SET
        rpm_limit            = COALESCE(p_rpm_limit, rpm_limit),
        monthly_token_budget = COALESCE(p_monthly_token_budget, monthly_token_budget),
        allowed_models       = COALESCE(p_allowed_models, allowed_models),
        fallback_models      = COALESCE(p_fallback_models, fallback_models),
        eval_sample_rate     = COALESCE(p_eval_sample_rate, eval_sample_rate)
    WHERE id = p_id
    RETURNING *
$$;

REVOKE ALL ON FUNCTION auth_api_key(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION auth_user_lookup(text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION platform_create_tenant(text, text, int, bigint, text[], text[], real) FROM PUBLIC;
REVOKE ALL ON FUNCTION platform_list_tenants() FROM PUBLIC;
REVOKE ALL ON FUNCTION platform_update_tenant(uuid, int, bigint, text[], text[], real) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION auth_api_key(text) TO tenantgate_app;
GRANT EXECUTE ON FUNCTION auth_user_lookup(text, text) TO tenantgate_app;
GRANT EXECUTE ON FUNCTION platform_create_tenant(text, text, int, bigint, text[], text[], real) TO tenantgate_app;
GRANT EXECUTE ON FUNCTION platform_list_tenants() TO tenantgate_app;
GRANT EXECUTE ON FUNCTION platform_update_tenant(uuid, int, bigint, text[], text[], real) TO tenantgate_app;
