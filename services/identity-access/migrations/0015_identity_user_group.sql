-- 0015 — Galaxy user groups (userGroup resource). name_normalized is the
-- case-folded unique key; name is the display text. No jsonb: every
-- filter/unique key is a typed column.
CREATE TABLE identity_user_group (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name            text NOT NULL,
  name_normalized text NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_identity_user_group_name CHECK (length(name) BETWEEN 1 AND 200),
  CONSTRAINT ck_identity_user_group_name_norm CHECK (length(name_normalized) BETWEEN 1 AND 200),
  CONSTRAINT uq_identity_user_group_name_normalized UNIQUE (name_normalized)
);
