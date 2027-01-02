-- 0165 — drop the superseded partial unassigned index
-- idx_project_customer_project_unassigned (0040) once the v2 index (0164)
-- covers the re-keyed two-column predicate. DSQL supports DROP INDEX.
-- Recorded fallback: if the runner or local subset refuses the drop, the
-- delivered index stays and is harmless (the v2 predicate is a subset of its
-- rows). One DDL statement per file (DSQL rule 9).
DROP INDEX idx_project_customer_project_unassigned;
