-- 0007 — async index for the health sweeper's due-query (design §2.1/§6):
-- live entries due for a check. Partial on deleted_at IS NULL (the sweeper
-- never checks soft-deleted entries). CREATE INDEX ASYNC per DSQL rule 6.
CREATE INDEX ASYNC hub_system_health_due_idx ON hub_system (health_checked_at) WHERE deleted_at IS NULL;