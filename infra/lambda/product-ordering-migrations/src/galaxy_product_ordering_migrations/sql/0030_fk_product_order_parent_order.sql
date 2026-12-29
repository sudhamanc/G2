-- 0030 — the same-component parent-order foreign key on product_order
-- (add-project-hierarchy-model, design › Data model › product-ordering;
-- task 1.2, blocker D1). Same-component FK only — the roll-up key points at
-- product_order(id); project_external_id (0028) is never an FK. Added NOT
-- VALID (DSQL release notes 2026-08-26 for FK); existing rows are NULL and
-- pass the FK, validated asynchronously by 0032. Plain REFERENCES, no
-- CASCADE, matching the delivered component convention.
ALTER TABLE product_order
  ADD CONSTRAINT fk_product_order_parent_order
  FOREIGN KEY (parent_order_id) REFERENCES product_order(id) NOT VALID;
