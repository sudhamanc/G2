-- 0033_validate_orchestration_audit_record_entity_type_check.sql — async
-- validation of the widened audit ``entity_type`` CHECK (add-capability-
-- registry, design › Detailed design §3.3). ALTER TABLE ASYNC … VALIDATE
-- CONSTRAINT validates existing rows as a DSQL job (every existing
-- entity_type is in the original enum — a subset — so it succeeds). The
-- constraint already applies to new writes (added NOT VALID in 0032).
-- One DDL statement per file.
ALTER TABLE ASYNC orchestration_audit_record
  VALIDATE CONSTRAINT ck_orchestration_audit_record_entity_type;
