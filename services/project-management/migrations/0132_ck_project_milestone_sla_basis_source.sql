-- 0132 — the project_milestone.sla_basis_source CHECK (add-four-date-model,
-- design › project-management DDL: two-value vocabulary
-- ``committed`` | ``leadTimeFallback``). Added NOT VALID; existing rows are
-- validated asynchronously by 0133 (NULL rows pass the CHECK). One DDL
-- statement per file.
ALTER TABLE project_milestone
  ADD CONSTRAINT ck_project_milestone_sla_basis_source
  CHECK (sla_basis_source IN ('committed','leadTimeFallback')) NOT VALID;
