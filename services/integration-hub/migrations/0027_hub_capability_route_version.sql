-- 0027 — hub_capability_route_version: immutable route versions that double
-- as the audit trail (the delivered hub_system_version precedent;
-- add-capability-registry, design §3.1). Append-only: every route create or
-- patch appends a row carrying the acting identity (actor = verified caller
-- subject), timestamp, snapshot and changed_fields; prior versions remain
-- readable. PRIMARY KEY (route_id, version) backstops version uniqueness in
-- the same OCC-guarded transaction as the head update. FK to the route head
-- only; no FK on capability_name/system_id/adapter_id. One DDL statement per
-- file.
CREATE TABLE IF NOT EXISTS hub_capability_route_version (
  route_id       uuid NOT NULL REFERENCES hub_capability_route (id),
  version        integer NOT NULL,
  action         text NOT NULL CHECK (action IN ('created','updated')),
  snapshot       jsonb NOT NULL,
  changed_fields jsonb NOT NULL DEFAULT '[]',
  actor          text NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (route_id, version)
);
