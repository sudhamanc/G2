-- 0127 — the project_order_item.sla_basis_source CHECK (add-four-date-model,
-- design › project-management DDL: two-value vocabulary
-- ``committed`` | ``leadTimeFallback``). Added NOT VALID; existing rows are
-- validated asynchronously by 0128 (NULL rows pass the CHECK). One DDL
-- statement per file.
ALTER TABLE project_order_item
  ADD CONSTRAINT ck_project_order_item_sla_basis_source
  CHECK (sla_basis_source IN ('committed','leadTimeFallback')) NOT VALID;
