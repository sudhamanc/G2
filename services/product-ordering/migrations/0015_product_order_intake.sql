-- 0015 — product_order intake additions (design › Data model; task 1.1).
-- One ALTER TABLE with multiple ADD COLUMN actions (DSQL's
-- ``ALTER TABLE name action [, ...]`` syntax — one statement). The agreement
-- reference (id + href) is typed (retrievable with the order; no filter on
-- them in this change); ``intake_path`` is a text + CHECK enum added via the
-- dedicated constraint migrations (0018 NOT VALID + 0019 async validate —
-- DSQL requires NOT VALID for ALTER TABLE ADD CONSTRAINT; existing rows are
-- NULL, which passes the CHECK); ``contracted_value_validation`` is the
-- opaque results blob (jsonb — never filtered). No index is added on the new
-- columns (nothing filters on them in this change).
ALTER TABLE product_order
  ADD COLUMN agreement_reference_id text,
  ADD COLUMN agreement_reference_href text,
  ADD COLUMN intake_path text,
  ADD COLUMN contracted_value_validation jsonb;