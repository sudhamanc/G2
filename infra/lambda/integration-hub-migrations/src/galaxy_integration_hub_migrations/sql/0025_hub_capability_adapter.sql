-- 0025 — hub_capability_adapter: binds one registered capability to one named
-- operation of one registered system (add-capability-registry, design §3.1).
-- capability_name is the typed filter column served by 0028's async index;
-- system/operation membership (registered non-deleted hub_system and its
-- declared operation) is validated in Python at save time — no FK on
-- capability_name, system_id or adapter_id (a system soft delete must not
-- block an adapter; DSQL FK violations are non-retryable). One DDL statement
-- per file.
CREATE TABLE IF NOT EXISTS hub_capability_adapter (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  capability_name text NOT NULL,
  system_id       text NOT NULL,
  operation       text NOT NULL,
  created_by      text NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_hub_capability_adapter_fields
    CHECK (capability_name <> '' AND system_id <> '' AND operation <> '')
);
