-- 0006 — the list/sort key: owner-keyed list, newest first.
-- No `DESC` on the index key: DSQL rejects sort order on index keys
-- (FeatureNotSupported; m-0756 precedent). The query still serves
-- `ORDER BY created_at DESC` via a backward scan of the index.
CREATE INDEX ASYNC idx_notification_owner_created
  ON notification (recipient_user_id, created_at);