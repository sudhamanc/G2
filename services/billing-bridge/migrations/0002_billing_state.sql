-- 0002_billing_state.sql — the local read model of confirmed billing state
-- (design §2). Grain: order id × order item id (one entry per grain; order
-- item ids are unique per order, and the pair is the safe total key). The
-- entry is created at submission (``pending``, in-flight set) or at the
-- non-billable outcome (``not-billable``, no in-flight) and updated only
-- inside the confirmation / failure transactions (D7).
-- ``in_flight_instruction_id`` is NOT a foreign key (logical reference;
-- written and cleared in the same transactions). A charge-stop in flight
-- keeps the state ``active`` (the stop is visible through the in-flight refs).
CREATE TABLE billing_state (
  id                         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  order_id                   text NOT NULL,
  order_item_id              text NOT NULL,
  billing_account_id         text NOT NULL,
  state                      text NOT NULL DEFAULT 'pending',
  last_transition_at         timestamptz NOT NULL DEFAULT now(),
  external_charge_ref        text,
  in_flight_instruction_id   uuid,
  in_flight_instruction_kind text,
  created_at                 timestamptz NOT NULL DEFAULT now(),
  updated_at                 timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_billing_state_grain UNIQUE (order_id, order_item_id),
  CONSTRAINT ck_billing_state_state CHECK (state IN
    ('not-billable','pending','active','stopped','failed')),
  CONSTRAINT ck_billing_state_in_flight_kind CHECK (in_flight_instruction_kind IS NULL
    OR in_flight_instruction_kind IN ('charge-start','charge-stop'))
);
