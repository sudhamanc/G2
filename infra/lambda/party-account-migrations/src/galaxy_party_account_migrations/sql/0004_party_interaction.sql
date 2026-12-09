-- 0004_party_interaction.sql — one recorded interaction per row (design §2).
-- type is a text + CHECK enum (DSQL has no CREATE TYPE); party_external_id and
-- order_id are typed columns for the two retrieval paths.
CREATE TABLE party_interaction (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  party_external_id text NOT NULL,
  order_id          text,
  type              text NOT NULL,
  timestamp         timestamptz NOT NULL,
  content           text NOT NULL,
  recorded_by       text NOT NULL,
  created_at        timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_party_interaction_type CHECK (type IN (
    'query', 'appointmentRequest', 'note', 'call', 'email', 'meeting', 'other'))
);
