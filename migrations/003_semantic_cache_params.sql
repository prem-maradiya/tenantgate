-- A semantic-cache hit must only reuse an answer produced under the same
-- generation settings and system prompt. Otherwise a request with
-- max_tokens=10, or with a different persona, could get someone's long
-- answer written for different instructions.
--
-- params_key = hash of (temperature, max_tokens, system prompt). Rows written
-- before this migration get '' and simply stop matching new requests.

ALTER TABLE semantic_cache ADD COLUMN params_key text NOT NULL DEFAULT '';

DROP INDEX IF EXISTS semantic_cache_tenant_model;
CREATE INDEX semantic_cache_lookup ON semantic_cache (tenant_id, model, params_key);
