-- 0001_hub_system.sql — the current registry entry (design §2.1, D6): the
-- version that determines call behavior. Typed filter columns (kind, mode,
-- health_status) are text + CHECK enums (DSQL has no CREATE TYPE); the jsonb
-- config blobs (auth, callback, timeouts, retry, rate_limit, operations,
-- health, queue) are never filtered or sorted on. Soft delete via deleted_at
-- keeps the hub_system_version FK valid and the audit trail complete; live
-- reads/invokes filter deleted_at IS NULL.
CREATE TABLE hub_system (
  id                text PRIMARY KEY,              -- caller-chosen kebab-case
  name              text NOT NULL,
  description       text,
  kind              text NOT NULL CHECK (kind IN ('fulfillment','billing','inventory','party','cpq')),
  mode              text NOT NULL CHECK (mode IN ('simulator','live')),
  base_url          text NOT NULL,
  auth              jsonb NOT NULL,                -- type, headerName?, tokenUrl?, scopes?, secretArn?
  callback          jsonb NOT NULL,                -- mode, verification, secretArn?
  timeouts          jsonb NOT NULL,                -- connectMs, readMs
  retry             jsonb NOT NULL,                -- maxAttempts, initialInterval, backoffCoefficient, maxInterval
  rate_limit        jsonb NOT NULL,                -- requestsPerSecond, burst
  operations        jsonb NOT NULL,                -- name, transport?, method?, path?, completion, requestMapping?, responseMapping?, externalRefPath?, status? (list)
  health            jsonb NOT NULL,                -- path, intervalMinutes
  queue             jsonb,                         -- type, destination, detailType? — required when any operation uses transport=queue
  health_status     text NOT NULL DEFAULT 'unknown' CHECK (health_status IN ('healthy','unhealthy','unknown')),
  health_checked_at timestamptz,
  current_version   integer NOT NULL DEFAULT 1,
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now(),
  deleted_at        timestamptz
);