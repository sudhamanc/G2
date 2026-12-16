-- 0014_notification_unresolved_resolution.sql — ops-visible record of
-- specifier-resolution gaps (a specifier that resolved to no one at event
-- time; no notification was produced for it).
CREATE TABLE notification_unresolved_resolution (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  rule_id           uuid NOT NULL,
  rule_name         text,
  category          text NOT NULL,
  source_ref        text NOT NULL,
  specifier_kind    text NOT NULL,
  specifier_value   text,
  detail            text,
  created_at        timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_unresolved_kind CHECK (specifier_kind IN
    ('taskOwner','projectPm','role','user'))
);