-- 0003 — the project order link (design §2). One row per product order
-- linked to the project; ``order_id`` (the TMF622 order id) is unique;
-- ``order_state`` and ``requested_completion_date`` are typed (filtered /
-- sorted on).
CREATE TABLE project_order (
  id                        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id       uuid NOT NULL REFERENCES project_customer_project(id),
  order_id                  text NOT NULL,
  order_state               text NOT NULL,
  requested_completion_date timestamptz,
  created_at                timestamptz NOT NULL DEFAULT now(),
  updated_at                timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_project_order_order UNIQUE (order_id)
);
