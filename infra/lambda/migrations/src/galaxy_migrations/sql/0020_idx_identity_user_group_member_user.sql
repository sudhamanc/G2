-- 0020 — the effective-coverage join: memberships by user, carrying group_id.
CREATE INDEX ASYNC idx_identity_user_group_member_user ON identity_user_group_member (user_id, group_id);
