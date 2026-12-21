-- 0050 (M22, optional) — the execution-readiness convention CHECK (design ›
-- Data model › M01 note: "if the final allocation grants an extra number, add
-- the convention CHECK"). The allocation 0029–0059 grants it. The pending|ready
-- enum is otherwise enforced at the domain layer (the only writer is the
-- readyForExecution command; the attribute is not patchable). NOT VALID — the
-- column was just added with DEFAULT 'pending', so existing rows satisfy it.
ALTER TABLE project_customer_project
  ADD CONSTRAINT ck_project_customer_project_readiness
    CHECK (execution_readiness IN ('pending', 'ready')) NOT VALID;