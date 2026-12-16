-- 0010 — the attempt-history lookup (by delivery, oldest first).
CREATE INDEX ASYNC idx_notification_attempt_delivery
  ON notification_delivery_attempt (delivery_id, created_at);