-- 0032_add_orchestration_audit_record_entity_type_check.sql — re-add the
-- audit ``entity_type`` CHECK widened with ``manualTask`` (add-capability-
-- registry, design › Detailed design §3.3; threat-model V-10). DSQL requires
-- CHECK constraints added via ALTER TABLE to use NOT VALID (the constraint
-- applies to new writes immediately; existing rows are validated
-- asynchronously by 0033). Every existing row's entity_type is in the
-- original enum — a subset of this one — so the async validation succeeds.
-- One DDL statement per file.
ALTER TABLE orchestration_audit_record
  ADD CONSTRAINT ck_orchestration_audit_record_entity_type
  CHECK (entity_type IN ('plan','planItem','manualTask')) NOT VALID;
