-- 0014 — contracted-value validation rules (design › Data model; task 1.1).
-- One row per contracted-value validation rule. ``ordered_value`` /
-- ``contracted_value`` are the selector documents (opaque jsonb — never
-- filtered on); ``comparison`` is a text + CHECK enum (DSQL has no CREATE
-- TYPE); ``enabled``/``priority`` are typed (the evaluation query filters/
-- sorts on them). The async index on (enabled, priority) is a separate
-- migration (0017) — the delivered runner applies one DDL statement per file.
CREATE TABLE contracted_value_validation_rule (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name               text NOT NULL,
  description        text,
  ordered_value      jsonb NOT NULL,
  contracted_value   jsonb NOT NULL,
  comparison         text NOT NULL CHECK (comparison IN ('lte', 'gte', 'eq', 'between', 'in')),
  enabled            boolean NOT NULL DEFAULT true,
  priority           integer NOT NULL,
  seeded             boolean NOT NULL DEFAULT false,
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now(),
  created_by         text,
  updated_by         text
);