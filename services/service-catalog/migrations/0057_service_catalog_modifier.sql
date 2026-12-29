-- 0057 — Modifier definition (add-archetype-registry, design › Data model;
-- ADR-0034). One DDL statement per file (DSQL rule 9). UUID PK via
-- gen_random_uuid(); code is unique and immutable (uq_sc_modifier_code);
-- value_type/status enums are text + CHECK (DSQL has no CREATE TYPE);
-- ck_sc_modifier_domain pins the value-domain shape (enumerated forbids bounds,
-- integer requires ordered minimum/maximum); allowed_values is jsonb evaluated
-- in memory and NEVER indexed, filtered or sorted (DSQL rule 5). No
-- foreign-key constraints (app-level integrity).
CREATE TABLE service_catalog_modifier (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  code           text NOT NULL CHECK (char_length(code) BETWEEN 1 AND 64),
  name           text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 256),
  description    text CHECK (char_length(description) <= 2000),
  effect         text NOT NULL CHECK (char_length(effect) BETWEEN 1 AND 2000),
  value_type     text NOT NULL CHECK (value_type IN ('enumerated', 'integer')),
  minimum        integer,
  maximum        integer,
  allowed_values jsonb NOT NULL DEFAULT '[]'::jsonb,
  status         text NOT NULL DEFAULT 'active'
                   CHECK (status IN ('active', 'retired')),
  created_by     text NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_sc_modifier_code UNIQUE (code),
  CONSTRAINT ck_sc_modifier_domain CHECK (
    (value_type = 'enumerated' AND minimum IS NULL AND maximum IS NULL)
    OR (value_type = 'integer' AND minimum IS NOT NULL AND maximum IS NOT NULL
        AND minimum <= maximum)
  )
);
