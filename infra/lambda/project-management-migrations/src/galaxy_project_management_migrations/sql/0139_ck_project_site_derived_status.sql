-- 0139 — the project_site.derived_status CHECK (add-four-date-model,
-- design › project-management DDL / ADR-0037: the seven-value vocabulary
-- complete, cancelled, rejected, jeopardyHeld, overdue, atRisk, onTrack).
-- Added NOT VALID; existing rows are validated asynchronously by 0140
-- (NULL rows pass the CHECK). One DDL statement per file.
ALTER TABLE project_site
  ADD CONSTRAINT ck_project_site_derived_status
  CHECK (derived_status IN ('complete','cancelled','rejected','jeopardyHeld','overdue','atRisk','onTrack')) NOT VALID;
