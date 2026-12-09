-- 0004_service_order_cancellation.sql — the cancellation record (design §2,
-- D11). ``state`` uses the TMF641 v4.2 ``TaskStateType`` subset this
-- component produces (``accepted``, ``inProgress``, ``done``). ``ponr_report``
-- holds the attached PONR fact when a cancellation is **blocked** by work
-- past PONR — the service order is **not** cancelled; the situation is
-- reported here for follow-on handling, never silently dropped. One active
-- cancellation per service order is enforced in the domain layer (an
-- existing row with state IN ('accepted','inProgress') → 409), not by a
-- partial unique index (DSQL does not document partial-index support).
CREATE TABLE service_order_cancellation (
  id                            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  service_order_id              uuid NOT NULL REFERENCES service_order(id),
  state                         text NOT NULL DEFAULT 'accepted',
  cancellation_reason           text,
  requested_cancellation_date   timestamptz,
  effective_cancellation_date   timestamptz,
  completion_message            text,
  ponr_report                   jsonb,
  created_at                    timestamptz NOT NULL DEFAULT now(),
  updated_at                    timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_service_order_cancellation_state
    CHECK (state IN ('accepted', 'inProgress', 'done'))
);