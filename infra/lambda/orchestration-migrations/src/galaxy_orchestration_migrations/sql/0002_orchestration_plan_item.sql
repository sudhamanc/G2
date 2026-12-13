-- 0002_orchestration_plan_item.sql — the plan graph (design › Data model).
-- ``state`` is a typed column with a text + CHECK enum over the 11 item
-- states. Every filtered/sorted field (``state``, ``plan_id``,
-- ``service_order_id``, ``product_order_id``, ``site_id``, ``due_date``,
-- ``jeopardy``) is a typed column — ``jsonb`` is not indexable in DSQL.
-- ``depends_on`` (graph edges), ``external_refs`` and ``resume_state`` are
-- opaque jsonb, never filtered or sorted on (edges are resolved in Python;
-- ``external_refs`` is external-origin data guarded by ``assert_no_secrets``
-- before persist — TM-ORCH-06). ``ponr`` flags the PONR step; ``past_ponr``
-- is the monotonic fact. ``execution_generation`` is the rollover/restart
-- counter; ``started_execution_generation`` / ``started_attempt`` back the
-- conditional-start state guard and sweeper reconciliation; ``execution_arn``
-- / ``execution_name`` / ``callback_id`` are written by the execution.
-- ``input_fingerprint`` is the build-time input fingerprint (D8 change
-- detection; m-1166): a stable SHA-256 over the item's build inputs written
-- **once** by the plan builder and never overwritten — a dedicated typed
-- column, NOT the ``resume_state`` slot (which is rollover-owned; a shared
-- slot would force the rollover writer to merge-preserve a build-time key).
CREATE TABLE IF NOT EXISTS orchestration_plan_item (
  id                         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  plan_id                    uuid NOT NULL REFERENCES orchestration_plan (id),
  service_order_id           text NOT NULL,
  product_order_id           text NOT NULL,
  service_order_item_id      text NOT NULL,
  pattern_id                 text NOT NULL,
  pattern_version            integer NOT NULL,
  step_id                    text NOT NULL,
  step_name                  text,
  site_id                    text,
  input_fingerprint          text,
  depends_on                 jsonb NOT NULL DEFAULT '[]',
  state                      text NOT NULL DEFAULT 'pending'
    CHECK (state IN ('pending','running','waiting','completed','failed','fallout',
                     'skipped','compensating','compensated','cancelled','rolled_over')),
  ponr                       boolean NOT NULL DEFAULT false,
  past_ponr                  boolean NOT NULL DEFAULT false,
  attempt                    integer NOT NULL DEFAULT 1,
  execution_generation       integer NOT NULL DEFAULT 1,
  started_execution_generation integer,
  started_attempt            integer,
  execution_arn              text,
  execution_name             text,
  callback_id                text,
  external_refs              jsonb NOT NULL DEFAULT '{}',
  jeopardy                   boolean NOT NULL DEFAULT false,
  jeopardy_raised_at         timestamptz,
  due_date                   timestamptz,
  resume_state               jsonb,
  last_error                 text,
  state_changed_at           timestamptz NOT NULL DEFAULT now(),
  created_at                 timestamptz NOT NULL DEFAULT now(),
  updated_at                 timestamptz NOT NULL DEFAULT now()
);