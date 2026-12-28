-- 0031_drop_orchestration_audit_record_entity_type_check.sql — drop the
-- audit ``entity_type`` inline CHECK before widening it (add-capability-
-- registry, design › Detailed design §3.3; threat-model V-10). DSQL has no
-- CREATE TYPE and CHECK constraints cannot be altered in place, so the enum
-- is widened by dropping the original inline CHECK (auto-named
-- ``orchestration_audit_record_entity_type_check``) and re-adding it in 0032
-- (NOT VALID) + 0033 (async validate) — the delivered 0013-0015 pattern.
-- One DDL statement per file.
ALTER TABLE orchestration_audit_record
  DROP CONSTRAINT orchestration_audit_record_entity_type_check;
