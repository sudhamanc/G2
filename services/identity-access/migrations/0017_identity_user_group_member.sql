-- 0017 — group members; membership crossed with identity_user_group_customer
-- yields the member's group-covered customers.
CREATE TABLE identity_user_group_member (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  group_id   uuid NOT NULL REFERENCES identity_user_group(id),
  user_id    text NOT NULL,
  added_at   timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_identity_user_group_member UNIQUE (group_id, user_id)
);
