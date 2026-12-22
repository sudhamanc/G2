-- 0050 (M22, optional) — the execution-readiness convention CHECK (design ›
-- Data model › M01 note: "if the final allocation grants an extra number, add
-- the convention CHECK"). The allocation 0029–0059 grants it. The pending|ready
-- enum is otherwise enforced at the domain layer (the only writer is the
-- readyForExecution command; the attribute is not patchable). NOT VALID — the
-- column was added nullable in 0029 (DSQL has no DEFAULT on ADD COLUMN) and
-- the idempotent backfill 0051 sets existing rows to 'pending'; NULL rows pass
-- the CHECK (NULL IN (…) is UNKNOWN) until the backfill lands.
ALTER TABLE project_customer_project
  ADD CONSTRAINT ck_project_customer_project_readiness
    CHECK (execution_readiness IN ('pending', 'ready')) NOT VALID;