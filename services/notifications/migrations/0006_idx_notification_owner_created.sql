-- 0006 — the list/sort key: owner-keyed list, newest first.
CREATE INDEX ASYNC idx_notification_owner_created
  ON notification (recipient_user_id, created_at DESC);