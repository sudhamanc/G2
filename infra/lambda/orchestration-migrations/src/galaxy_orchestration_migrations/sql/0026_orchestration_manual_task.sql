-- 0026_orchestration_manual_task.sql — the manual-task store (add-capability-
-- registry, design › Detailed design §3.3; ADR-0036). ``state`` is a text +
-- CHECK enum (``open|completed|cancelled``); every ref/filter/sort field is a
-- typed column (DSQL rule 5 — jsonb is not indexable). ``characteristics`` is
-- the order item's snapshot, guarded by ``assert_no_secrets`` before write,
-- never filtered or indexed. No ``completion_data`` column (confinement:
-- completion data lives only on ``orchestration_plan_item``). One open task
-- per plan item is enforced by the partial unique index in 0027.
CREATE TABLE IF NOT EXISTS orchestration_manual_task (
  id                     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  plan_item_id           uuid NOT NULL REFERENCES orchestration_plan_item (id),
  plan_id                uuid NOT NULL REFERENCES orchestration_plan (id),
  product_order_id       text NOT NULL,
  service_order_id       text NOT NULL,
  service_order_item_id  text NOT NULL,
  site_id                text,
  capability             text NOT NULL,
  state                  text NOT NULL DEFAULT 'open'
    CHECK (state IN ('open','completed','cancelled')),
  characteristics        jsonb NOT NULL DEFAULT '[]',
  completed_at           timestamptz,
  completed_by           text,
  created_at             timestamptz NOT NULL DEFAULT now(),
  updated_at             timestamptz NOT NULL DEFAULT now()
);
