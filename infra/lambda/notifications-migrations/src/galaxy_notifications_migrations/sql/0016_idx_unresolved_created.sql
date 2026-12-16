-- 0016 — the ops list sorts newest first.
CREATE INDEX ASYNC idx_unresolved_created ON notification_unresolved_resolution (created_at DESC);