-- 0121 — the created_at index on project_flowback_rejection
-- (add-appointment-flowback, design › Data model › 2) — the operations
-- browse path. One DDL statement per file.
CREATE INDEX ASYNC project_flowback_rejection_created_idx
  ON project_flowback_rejection (created_at);