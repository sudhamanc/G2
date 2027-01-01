-- 0019 — the caller's administered group ids (policy helper opt-in read).
CREATE INDEX ASYNC idx_identity_user_group_admin_user ON identity_user_group_admin (user_id);
