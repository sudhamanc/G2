-- 0011 — async index for the per-system OpenAPI upload listing (design
-- §2.1/§7): uploads of a system, newest first. CREATE INDEX ASYNC per DSQL
-- rule 6. No `DESC` on the index key (DSQL rejects sort order on index keys —
-- FeatureNotSupported, first dev deploy 2026-12-08); the ascending B-tree
-- still serves `ORDER BY created_at DESC` via a backward scan. DEPLOY FIX:
-- the source-of-truth copy in services/integration-hub/migrations/ needs the
-- same change (parity test).
CREATE INDEX ASYNC hub_openapi_system_idx ON hub_openapi (system_id, created_at);