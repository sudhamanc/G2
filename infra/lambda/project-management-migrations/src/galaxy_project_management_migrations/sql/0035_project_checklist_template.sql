-- 0035 (M07) — the checklist template (design › Data model › M07, D5).
-- kind handoff|closure; the priority is the default-template selection
-- tie-break (the single active template of the kind, or the lowest priority
-- when several are active). Templates are DSQL configuration; instances are
-- created with the project and never mutated retroactively.
CREATE TABLE project_checklist_template (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  kind       text NOT NULL CHECK (kind IN ('handoff', 'closure')),
  name       text NOT NULL,
  priority   integer NOT NULL DEFAULT 0,
  active     boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);