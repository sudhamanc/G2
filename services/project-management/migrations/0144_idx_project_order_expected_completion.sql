-- 0144 — the project_order.expected_completion_date index
-- (add-four-date-model, design › project-management DDL): serves reads and
-- the evaluator ordering on the committed date. One DDL statement per file.
CREATE INDEX ASYNC project_order_expected_completion_idx
ON project_order (expected_completion_date);
