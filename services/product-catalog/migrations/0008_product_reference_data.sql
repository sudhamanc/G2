-- 0008 — Operational reference-data registry (add-reference-data-management,
-- design › Data model; ADR-0021 decision 2). One DDL statement per file (DSQL
-- rule 9). UUID PK via gen_random_uuid(); the type and status enums are
-- text + CHECK (DSQL has no CREATE TYPE); UNIQUE(type, code) is the
-- concurrency guard for creation (OM-CAT traceability, requirement
-- "unique within a type"); every filtered/sorted field (type, status) is a
-- typed column; attributes is jsonb and is NEVER indexed, filtered or sorted
-- on (DSQL rule 5 — nothing in the spec filters attributes). The code/name
-- length CHECKs mirror the contract bounds; the F-2 description bound is a
-- nullable CHECK (threat-model F-2). The code charset (F-3 pin
-- ^[A-Za-z0-9._-]{1,128}$) is enforced at the Pydantic boundary + the
-- contract pattern, not in DDL.
CREATE TABLE product_catalog_reference_data (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  type         text NOT NULL,
  code         text NOT NULL CHECK (char_length(code) BETWEEN 1 AND 128),
  name         text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 256),
  description  text CHECK (char_length(description) <= 2000),
  status       text NOT NULL DEFAULT 'active',
  attributes   jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_by   text NOT NULL,
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_product_reference_data_type_code
    UNIQUE (type, code),
  CONSTRAINT ck_product_reference_data_type
    CHECK (type IN ('vendor', 'accessProvider', 'reasonCode')),
  CONSTRAINT ck_product_reference_data_status
    CHECK (status IN ('active', 'retired'))
);