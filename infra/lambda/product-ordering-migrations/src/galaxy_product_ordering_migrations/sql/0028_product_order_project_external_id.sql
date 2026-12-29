-- 0028 — the referenced project external id on product_order
-- (add-project-hierarchy-model, design › Data model › product-ordering;
-- task 1.2, blocker D1). Plain ``ADD COLUMN``. Carries project-management's
-- ``customerProject.id`` as typed text for retrieval and events; validated at
-- intake, **never** a foreign key — each component owns its tables, so there
-- is no cross-component FK (design › Data model).
ALTER TABLE product_order ADD COLUMN project_external_id text;
