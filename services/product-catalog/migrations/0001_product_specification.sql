-- 0001_product_specification.sql — one row per specification VERSION (design
-- §2 / D2). One DDL statement per file (DSQL rule 9). UUID PK via
-- gen_random_uuid(); the lifecycle_status enum is text + CHECK (DSQL has no
-- CREATE TYPE); UNIQUE(family_key, version_number) is the concurrency guard
-- for version creation (design §3.2 / threat-model T-13). Every filtered or
-- sorted field (lifecycle_status, name) is a typed column; the family_key slug
-- is server-derived and never caller-controlled.
CREATE TABLE product_specification (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  family_key       text NOT NULL,
  family_name      text NOT NULL,
  version_number   integer NOT NULL,
  name             text NOT NULL,
  description      text,
  lifecycle_status text NOT NULL DEFAULT 'draft',
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_product_spec_family_version
    UNIQUE (family_key, version_number),
  CONSTRAINT ck_product_spec_lifecycle
    CHECK (lifecycle_status IN ('draft', 'test', 'active', 'retired'))
);
