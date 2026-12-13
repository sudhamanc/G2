-- 0017 — async index on the contracted-value-rule evaluation read (design ›
-- Data model; task 1.1). The per-submission read is
-- ``WHERE enabled = true ORDER BY priority``; CREATE INDEX ASYNC per DSQL
-- rule 6 (separate file — the delivered runner applies one DDL statement per
-- file/transaction).
CREATE INDEX ASYNC idx_contracted_value_rule_enabled_priority
  ON contracted_value_validation_rule (enabled, priority);