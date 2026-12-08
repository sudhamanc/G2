-- 0001_party_customer.sql — one projected customer per row (design §2).
-- external_id + system_of_record carry the cross-source natural key
-- (UNIQUE per system of record); external_id is the PM-scoping key (ADR-0011).
-- Sync upserts only — a reference absent from a later listing is never deleted
-- (last-known-good survives; ADR-0010).
CREATE TABLE party_customer (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  external_id       text NOT NULL,
  system_of_record  text NOT NULL,
  name              text NOT NULL,
  description       text,
  status            text,
  last_synced_at    timestamptz NOT NULL DEFAULT now(),
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_party_customer_external UNIQUE (system_of_record, external_id)
);
