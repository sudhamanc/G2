-- 0129 — the project_order_item.derived_status CHECK (add-four-date-model,
-- design › project-management DDL / ADR-0042: the seven-value vocabulary
-- complete, cancelled, rejected, jeopardyHeld, overdue, atRisk, onTrack).
-- Added NOT VALID; existing rows are validated asynchronously by 0130
-- (NULL rows pass the CHECK). One DDL statement per file.
ALTER TABLE project_order_item
  ADD CONSTRAINT ck_project_order_item_derived_status
  CHECK (derived_status IN ('complete','cancelled','rejected','jeopardyHeld','overdue','atRisk','onTrack')) NOT VALID;
