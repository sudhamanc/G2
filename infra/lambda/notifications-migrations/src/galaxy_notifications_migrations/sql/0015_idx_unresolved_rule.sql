-- 0015 — the ops diagnosis filter by rule.
CREATE INDEX ASYNC idx_unresolved_rule ON notification_unresolved_resolution (rule_id);