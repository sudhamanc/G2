-- 0142 — the project_order_item.derived_status index (add-four-date-model,
-- design › project-management DDL): serves derived-status roll-ups over the
-- site-service rows. One DDL statement per file.
CREATE INDEX ASYNC project_order_item_derived_status_idx
ON project_order_item (derived_status);
