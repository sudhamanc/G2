-- 0001_notification_rule.sql — rules-as-data (one row per rule; design › Data model).
-- The multi-valued rule configuration (event_types, channels,
-- recipient_specifiers) stores as jsonb arrays with jsonb_typeof CHECKs —
-- DSQL has NO array columns (verified against current docs 2026-12-14).
-- None of these fields is filtered, joined or sorted in SQL (rules load
-- whole per batch — D8), so the typed-column promotion rule is not engaged.
CREATE TABLE notification_rule (
  id                      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name                    text NOT NULL,
  category                text NOT NULL,
  trigger_kind            text NOT NULL,
  event_types             jsonb NOT NULL DEFAULT '[]'::jsonb,
  payload_filter          jsonb NOT NULL DEFAULT '{}'::jsonb,
  sweep_window_days       integer,
  channels                jsonb NOT NULL,
  recipient_specifiers    jsonb NOT NULL,
  severity                text NOT NULL,
  in_app_title_template   text NOT NULL,
  in_app_body_template    text NOT NULL,
  email_subject_template  text NOT NULL,
  email_body_template     text NOT NULL,
  enabled                 boolean NOT NULL DEFAULT true,
  created_at              timestamptz NOT NULL DEFAULT now(),
  updated_at              timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_rule_category CHECK (category IN
    ('jeopardy','milestone-reached','po-sent','task-due','overdue','at-risk')),
  CONSTRAINT ck_rule_trigger_kind CHECK (trigger_kind IN ('event','sweep')),
  CONSTRAINT ck_rule_severity CHECK (severity IN ('info','warning','critical')),
  CONSTRAINT ck_rule_event_types CHECK (jsonb_typeof(event_types) = 'array'),
  CONSTRAINT ck_rule_payload_filter CHECK (jsonb_typeof(payload_filter) = 'object'),
  CONSTRAINT ck_rule_channels CHECK (jsonb_typeof(channels) = 'array'),
  CONSTRAINT ck_rule_specifiers CHECK (jsonb_typeof(recipient_specifiers) = 'array')
);