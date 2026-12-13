-- 0016 — async index on the routing-rule evaluation read (design › Data
-- model; task 1.1). The per-submission read is
-- ``WHERE enabled = true ORDER BY priority, created_at``; CREATE INDEX ASYNC
-- per DSQL rule 6 (separate file — the delivered runner applies one DDL
-- statement per file/transaction).
CREATE INDEX ASYNC idx_intake_routing_rule_enabled_priority
  ON intake_routing_rule (enabled, priority);