-- 0002_party_role.sql — one projected party role per row (design §2).
-- customer_external_id is the typed PM-scoping column (the filter key);
-- attributes is opaque jsonb (the TMF characteristic[]), never filtered on
-- (DSQL rule 5).
CREATE TABLE party_role (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  external_id          text NOT NULL,
  system_of_record     text NOT NULL,
  name                 text NOT NULL,
  role                 text,
  customer_external_id text NOT NULL,
  attributes           jsonb NOT NULL DEFAULT '{}'::jsonb,
  status               text,
  last_synced_at       timestamptz NOT NULL DEFAULT now(),
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_party_role_external UNIQUE (system_of_record, external_id)
);
