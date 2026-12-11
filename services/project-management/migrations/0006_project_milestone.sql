-- 0006 — the milestone table (design §2, D7: one milestone per order).
-- ``due_date`` is typed (sorted on); ``state`` / ``jeopardy`` are typed;
-- ``achieved_at`` is set on achievement.
CREATE TABLE project_milestone (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  order_project_id    uuid NOT NULL REFERENCES project_order(id),
  name                text NOT NULL,
  due_date            timestamptz NOT NULL,
  state               text NOT NULL DEFAULT 'pending',
  jeopardy            boolean NOT NULL DEFAULT false,
  jeopardy_reason     text,
  achieved_at         timestamptz,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_project_milestone_state CHECK (state IN ('pending', 'achieved')),
  CONSTRAINT uq_project_milestone_order UNIQUE (order_project_id)
);
