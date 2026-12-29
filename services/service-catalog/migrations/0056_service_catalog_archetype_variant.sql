-- 0056 — Archetype variant rules (add-archetype-registry, design › Data
-- model). One DDL statement per file (DSQL rule 9). Child rows keyed per
-- archetype with a non-negative ordered position (unique per archetype;
-- variants are replaced wholesale in the same transaction); pattern_id is the
-- typed variant-pattern reference for the pattern-retirement + reservation
-- guards; condition is jsonb evaluated in memory and NEVER indexed, filtered or
-- sorted (DSQL rule 5). No foreign-key constraints (app-level integrity).
CREATE TABLE service_catalog_archetype_variant (
  id                      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  archetype_id            uuid NOT NULL,
  position                integer NOT NULL,
  pattern_id              uuid NOT NULL,
  ponr_milestone_override text CHECK (char_length(ponr_milestone_override) BETWEEN 1 AND 200),
  condition               jsonb NOT NULL DEFAULT '[]'::jsonb,
  CONSTRAINT uq_sc_archetype_variant_position UNIQUE (archetype_id, position),
  CONSTRAINT ck_sc_archetype_variant_position CHECK (position >= 0)
);
