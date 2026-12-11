-- 0003_hub_mapping.sql — versioned JSONata mappings (ADR-0006 pattern, D7).
-- At most one ACTIVE version per mapping id, enforced transactionally
-- (design §2.4: retire previous active + activate target in one transaction),
-- not by a partial unique index. The expression is text (the JSONata source),
-- not jsonb. Lifecycle: proposed → active → retired.
CREATE TABLE hub_mapping (
  id           text NOT NULL,                      -- caller-chosen kebab-case, globally unique
  version      integer NOT NULL,
  system_id    text NOT NULL REFERENCES hub_system (id),
  direction    text NOT NULL CHECK (direction IN ('request','response')),
  status       text NOT NULL CHECK (status IN ('proposed','active','retired')),
  expression   text NOT NULL,                      -- the JSONata source (text, not jsonb)
  description  text,
  created_by   text NOT NULL,
  created_at   timestamptz NOT NULL DEFAULT now(),
  activated_at timestamptz,
  retired_at   timestamptz,
  PRIMARY KEY (id, version)
);