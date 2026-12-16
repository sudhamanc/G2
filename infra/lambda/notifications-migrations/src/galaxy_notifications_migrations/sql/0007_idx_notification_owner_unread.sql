-- 0007 — unread filter + unread count (owner-keyed aggregates only).
CREATE INDEX ASYNC idx_notification_owner_unread
  ON notification (recipient_user_id, state) WHERE channel = 'in-app';