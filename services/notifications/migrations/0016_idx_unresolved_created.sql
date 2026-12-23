-- 0016 — the ops list sorts newest first.
-- No `DESC` on the index key: DSQL rejects sort order on index keys
-- (FeatureNotSupported; m-0756 precedent). `ORDER BY created_at DESC` is
-- served via a backward scan of the index.
CREATE INDEX ASYNC idx_unresolved_created ON notification_unresolved_resolution (created_at);