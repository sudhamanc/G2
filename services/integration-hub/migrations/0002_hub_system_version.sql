-- 0002_hub_system_version.sql — immutable version rows; doubles as the audit
-- trail (D6). Append-only: never updated or deleted (the audit trail is a
-- query on this table; the spec's "prior versions remain readable"). The
-- snapshot carries the full entry content at this version — no secret values
-- ever (ARN references only, D12).
CREATE TABLE hub_system_version (
  system_id      text NOT NULL REFERENCES hub_system (id),
  version        integer NOT NULL,
  action         text NOT NULL CHECK (action IN ('created','updated','deleted')),
  snapshot       jsonb NOT NULL,                   -- full entry content at this version (no secret values)
  changed_fields jsonb NOT NULL,                   -- field names the patch touched
  actor          text NOT NULL,                    -- user sub or client id
  created_at     timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (system_id, version)
);