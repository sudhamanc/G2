-- 0066 — write-skew serializer for the registry's local cross-row invariants
-- (add-archetype-registry, design › Data model; threat-model F-1; ADR-0034
-- decision 8). One shared guard row, constant guard_key = 'archetype-registry'
-- (no seed row: the first write upserts (guard_key, 1) and bumps row_version
-- per committed transaction). Every archetype/modifier write transaction and
-- fulfillment-pattern retirement upserts this row first; OCC write-write
-- collision on it is the serializer. Mirrors service_catalog_promotion_family_guard.
CREATE TABLE service_catalog_registry_guard (
  guard_key   text PRIMARY KEY,
  row_version integer NOT NULL DEFAULT 0,
  updated_at  timestamptz NOT NULL DEFAULT now()
);
