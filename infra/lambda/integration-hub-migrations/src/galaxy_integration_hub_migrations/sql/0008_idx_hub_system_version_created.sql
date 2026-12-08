-- 0008 — async index for the audit-trail query (design §2.1, D6): a system's
-- version history, newest first. CREATE INDEX ASYNC per DSQL rule 6.
-- No `DESC` on the index key: DSQL rejects sort order on index keys
-- (FeatureNotSupported "specifying sort order not supported for index keys",
-- observed on the first dev deploy 2026-12-08). The ascending B-tree still
-- serves `ORDER BY created_at DESC` via a backward scan, so "newest first"
-- is preserved. DEPLOY FIX: the source-of-truth copy in
-- services/integration-hub/migrations/ needs the same change (parity test).
CREATE INDEX ASYNC hub_system_version_created_idx ON hub_system_version (system_id, created_at);