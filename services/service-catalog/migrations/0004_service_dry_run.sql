-- 0004 — One row per (pattern, hash) that dry-ran successfully; upsert + prune bound growth (TM-SC-4).
-- (design › Data model, one DDL statement per file, DSQL rule 9)
CREATE TABLE service_catalog_dry_run (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  pattern_id     uuid NOT NULL,
  content_sha256 text NOT NULL,
  created_by     text NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_sc_dry_run UNIQUE (pattern_id, content_sha256)
);
