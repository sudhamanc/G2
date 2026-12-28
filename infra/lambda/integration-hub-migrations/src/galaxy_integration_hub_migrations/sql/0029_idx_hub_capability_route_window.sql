-- 0029 — async index for the effective-window lookup (add-capability-registry,
-- design §3.1): serves the resolution prefilter on typed columns only
-- (capability_name = ? AND effective_from <= instant AND (effective_to IS NULL
-- OR instant < effective_to)); the jsonb conditions blob is never in SQL.
-- CREATE INDEX ASYNC per DSQL rule 6 (the migration runner waits for the job
-- before returning). One DDL statement per file.
CREATE INDEX ASYNC hub_capability_route_window_idx
ON hub_capability_route (capability_name, effective_from, effective_to);
