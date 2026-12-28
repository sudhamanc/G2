-- 0055 — Archetype registry definition (add-archetype-registry, design › Data
-- model; ADR-0034). One DDL statement per file (DSQL rule 9). UUID PK via
-- gen_random_uuid(); code is unique and immutable (uq_sc_archetype_code); the
-- status enum is text + CHECK (DSQL has no CREATE TYPE); pattern_id is a typed
-- base-pattern reference the retirement/reservation guards filter on;
-- applicable_modifiers is jsonb evaluated in memory and NEVER indexed, filtered
-- or sorted (DSQL rule 5); no foreign-key constraints (app-level integrity).
-- created_by is the caller's Cognito sub; created_at/updated_at are server
-- timestamps.
CREATE TABLE service_catalog_archetype (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  code                 text NOT NULL CHECK (char_length(code) BETWEEN 1 AND 64),
  name                 text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 256),
  description          text CHECK (char_length(description) <= 2000),
  status               text NOT NULL DEFAULT 'active'
                         CHECK (status IN ('active', 'retired')),
  pattern_id           uuid NOT NULL,
  ponr_milestone       text NOT NULL CHECK (char_length(ponr_milestone) BETWEEN 1 AND 200),
  applicable_modifiers jsonb NOT NULL DEFAULT '[]'::jsonb,
  created_by           text NOT NULL,
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_sc_archetype_code UNIQUE (code)
);
