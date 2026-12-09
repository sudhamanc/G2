-- 0005_product_order_cancellation.sql — the cancellation record (design §2,
-- D7). ``state`` uses the TMF622 v5 TaskStateType subset this component
-- produces (acknowledged / inProgress / done). ``ponr_report`` holds the
-- attached PONR fact ({pastPONR, reportedBy?, details?, reportedAt}) — opaque,
-- never filtered on. **One active cancellation per order** is enforced in the
-- domain layer (an existing row with state IN ('acknowledged','inProgress') →
-- 409), not by a partial unique index (DSQL does not document partial-index
-- support). Plain REFERENCES, no CASCADE.
CREATE TABLE product_order_cancellation (
  id                            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  order_id                      uuid NOT NULL REFERENCES product_order(id),
  state                         text NOT NULL DEFAULT 'acknowledged',
  cancellation_reason           text,
  requested_cancellation_date   timestamptz,
  ponr_report                   jsonb,
  effective_cancellation_date   timestamptz,
  created_at                    timestamptz NOT NULL DEFAULT now(),
  updated_at                    timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_product_order_cancellation_state
    CHECK (state IN ('acknowledged', 'inProgress', 'done'))
);