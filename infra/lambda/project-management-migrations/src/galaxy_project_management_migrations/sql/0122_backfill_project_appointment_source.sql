-- 0122 — backfill (DML-only file; idempotent — a no-op once every row carries
-- a value). DSQL does not support DEFAULT on ALTER TABLE ADD COLUMN (0115), so
-- the idempotent backfill sets every existing row to 'native' (the pre-
-- flowback convention — every delivered appointment is native). Runs after
-- the 0117 async validation: NULL rows pass the 0116 enum CHECK (NULL IN (…)
-- is UNKNOWN), so the validation succeeds either way.
UPDATE project_appointment
  SET source = 'native'
  WHERE source IS NULL;