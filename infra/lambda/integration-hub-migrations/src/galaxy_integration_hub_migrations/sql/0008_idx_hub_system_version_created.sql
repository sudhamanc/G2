-- 0008 — async index for the audit-trail query (design §2.1, D6): a system's
-- version history, newest first. CREATE INDEX ASYNC per DSQL rule 6.
CREATE INDEX ASYNC hub_system_version_created_idx ON hub_system_version (system_id, created_at DESC);