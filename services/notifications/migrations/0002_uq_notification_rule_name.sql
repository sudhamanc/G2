-- 0002 — the rule name unique index IS the idempotent-seeding key
-- (ensure-by-natural-key; the seed CR's ON CONFLICT target).
CREATE UNIQUE INDEX ASYNC uq_notification_rule_name ON notification_rule (name);