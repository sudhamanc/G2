-- 0045 (M17) — one checklist per project per kind (design › Data model › M17,
-- D5): the instantiation invariant (a redelivered creation event is a no-op —
-- 23505 → re-read the committed instance) and the lookup.
CREATE UNIQUE INDEX ASYNC uq_project_checklist_project_kind
  ON project_checklist (customer_project_id, kind);