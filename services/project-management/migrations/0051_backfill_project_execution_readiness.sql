-- 0051 — backfill (DML-only file; idempotent — a no-op once every row carries
-- a value). DSQL does not support DEFAULT on ALTER TABLE ADD COLUMN (0029), so
-- the idempotent backfill sets every existing row to 'pending' (the M01
-- convention — the only writer is the readyForExecution command; the domain
-- reads a NULL as 'pending' until this lands). Number inside the allocated
-- 0029–0059 range (m-2589).
UPDATE project_customer_project
  SET execution_readiness = 'pending'
  WHERE execution_readiness IS NULL;