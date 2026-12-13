-- 0003_orchestration_fallout_task.sql — the fallout queue (design › Data
-- model). ``state`` and ``last_action`` are text + CHECK enums. ``payload``
-- is jsonb, redacted at write time (``assert_no_secrets`` before insert —
-- TM-ORCH-06; never secrets/PII). The genuinely partial unique index
-- (0016) enforces one open task per item: an item may gain a new task after
-- a retry falls out again.
CREATE TABLE IF NOT EXISTS orchestration_fallout_task (
  id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  plan_id               uuid NOT NULL REFERENCES orchestration_plan (id),
  item_id               uuid NOT NULL REFERENCES orchestration_plan_item (id),
  product_order_id      text NOT NULL,
  service_order_id      text NOT NULL,
  state                 text NOT NULL DEFAULT 'open' CHECK (state IN ('open','resolved','cancelled')),
  failure_reason        text NOT NULL,
  failure_code          text,
  attempts              integer NOT NULL,
  payload               jsonb NOT NULL DEFAULT '{}',
  last_action           text CHECK (last_action IN ('retry','skip','compensate','cancel')),
  action_comment        text,
  resolved_at           timestamptz,
  created_at            timestamptz NOT NULL DEFAULT now(),
  updated_at            timestamptz NOT NULL DEFAULT now()
);