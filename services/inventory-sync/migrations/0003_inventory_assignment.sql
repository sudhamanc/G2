-- 0003_inventory_assignment.sql — one row per inventory type: the type ->
-- registry-entry mapping (m-0303, design §2). ``system_id`` NULL is the
-- explicit unassigned marker (a submission for that type is rejected 400).
-- Seeded by the migration custom resource: product/service -> the simulator
-- registry entry, resource -> NULL.
CREATE TABLE inventory_assignment (
  inventory_type  text PRIMARY KEY,
  system_id       text,
  updated_at      timestamptz NOT NULL DEFAULT now(),
  updated_by      text,
  CONSTRAINT ck_inventory_assignment_type CHECK (inventory_type IN ('product','service','resource'))
);
