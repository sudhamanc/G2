-- 0003 — the consumer loads WHERE enabled (D8: per batch, no cache);
-- the reconciler aggregates event types app-side.
CREATE INDEX ASYNC idx_notification_rule_enabled ON notification_rule (enabled);