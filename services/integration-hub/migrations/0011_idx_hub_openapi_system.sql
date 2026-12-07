-- 0011 — async index for the per-system OpenAPI upload listing (design
-- §2.1/§7): uploads of a system, newest first. CREATE INDEX ASYNC per DSQL
-- rule 6.
CREATE INDEX ASYNC hub_openapi_system_idx ON hub_openapi (system_id, created_at DESC);