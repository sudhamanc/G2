-- 0005 — THE authoritative dedup guarantee (D2): a redelivery after a partial
-- commit inserts nothing (UniqueViolation → skip, not retry). The API-level
-- 409s are natural-key conflicts (rule name), not this.
CREATE UNIQUE INDEX ASYNC uq_notification_source_recipient_channel
  ON notification (source_event_id, recipient_user_id, channel);