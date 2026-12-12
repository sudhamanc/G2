-- 0013 — intake routing rules (design › Data model; ADR-0019; task 1.1).
-- One row per intake routing rule. ``condition`` is the restricted typed
-- predicate list (data, not code — ADR-0019) as opaque jsonb (never
-- filtered on); ``target_path`` and ``enabled`` are typed (the evaluation
-- query filters/sorts on them) with a text + CHECK enum (DSQL has no CREATE
-- TYPE); ``priority`` is the stored evaluation order (lower first; ties by
-- ``created_at``); ``condition_version`` carries the vocabulary version;
-- ``seeded`` marks the shipped default rule set (re-seed never clobbers an
-- edit). The async index on (enabled, priority) is a separate migration
-- (0016) — the delivered runner applies one DDL statement per file.
CREATE TABLE intake_routing_rule (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name               text NOT NULL,
  description        text,
  condition          jsonb NOT NULL,
  target_path        text NOT NULL CHECK (target_path IN ('transactional', 'agreement')),
  enabled            boolean NOT NULL DEFAULT true,
  priority           integer NOT NULL,
  condition_version  text NOT NULL DEFAULT '1.0',
  seeded             boolean NOT NULL DEFAULT false,
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now(),
  created_by         text,
  updated_by         text
);