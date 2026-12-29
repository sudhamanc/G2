-- 0064 — re-add the audit entity_type CHECK with archetype and modifier
-- appended (add-archetype-registry, design › Data model). DSQL requires CHECK
-- constraints added via ALTER TABLE to use NOT VALID (the constraint applies to
-- new writes immediately; existing rows are validated asynchronously by 0065).
-- Every existing row's entity_type is in the original vocabulary — a subset of
-- this one — so the async validation always succeeds. One DDL statement per
-- file.
ALTER TABLE service_catalog_audit_record
  ADD CONSTRAINT ck_sc_audit_entity_type
  CHECK (entity_type IN ('serviceSpecification', 'decompositionRule', 'promotionRequest',
                         'archetype', 'modifier')) NOT VALID;
