-- 0016 — group administrators (the administeredGroups context source, ADR-0051).
-- user_id is the Cognito sub, validated as an existing active user by the
-- handler (no FK to identity_user: the delivered identity_customer_assignment
-- pattern). FK violations are non-retryable; the handler deletes children
-- before the group row.
CREATE TABLE identity_user_group_admin (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  group_id   uuid NOT NULL REFERENCES identity_user_group(id),
  user_id    text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_identity_user_group_admin UNIQUE (group_id, user_id)
);
