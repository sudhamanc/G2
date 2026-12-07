-- 0003_party_account.sql — one projected billing account per row (design §2);
-- same projection rules as party_role.
CREATE TABLE party_account (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  external_id          text NOT NULL,
  system_of_record     text NOT NULL,
  name                 text NOT NULL,
  account_type         text,
  state                text,
  customer_external_id text NOT NULL,
  last_synced_at       timestamptz NOT NULL DEFAULT now(),
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_party_account_external UNIQUE (system_of_record, external_id)
);
