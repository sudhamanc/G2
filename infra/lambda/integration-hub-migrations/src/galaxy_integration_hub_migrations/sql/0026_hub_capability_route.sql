-- 0026 — hub_capability_route: the current head of an effective-dated routing
-- rule (add-capability-registry, design §3.1; ADR-0037). Typed columns cover
-- every filtered, sorted or compared field (capability_name, adapter_id,
-- priority, effective_from, effective_to); conditions is opaque jsonb
-- evaluated by the pure Python matcher and is never filtered, sorted or
-- compared in SQL. UNIQUE (capability_name, priority) is the race-safe
-- backstop for duplicate priorities (23505 -> 409); the effective window is
-- half-open (effective_from <= instant < effective_to). current_version is the
-- head's version pointer into hub_capability_route_version (0027). One DDL
-- statement per file.
CREATE TABLE IF NOT EXISTS hub_capability_route (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  capability_name text NOT NULL,
  adapter_id      uuid NOT NULL,
  priority        integer NOT NULL,
  effective_from  timestamptz NOT NULL,
  effective_to    timestamptz,
  conditions      jsonb NOT NULL DEFAULT '{}',
  current_version integer NOT NULL DEFAULT 1,
  created_by      text NOT NULL,
  updated_by      text NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_hub_capability_route_priority CHECK (priority > 0),
  CONSTRAINT ck_hub_capability_route_window
    CHECK (effective_to IS NULL OR effective_to > effective_from),
  CONSTRAINT ck_hub_capability_route_version CHECK (current_version >= 1),
  CONSTRAINT hub_capability_route_priority_uk UNIQUE (capability_name, priority)
);
