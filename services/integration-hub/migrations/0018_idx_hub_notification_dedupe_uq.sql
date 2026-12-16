-- 0018 — the dedupe unique key (add-appointment-flowback, design › Data model
-- › 1; D4). The migration runner waits for async index jobs (delivered
-- galaxy_common.db.migrate), so the key is enforced before the route serves
-- traffic. Rejected rows carry NULLs — Postgres/DSQL unique semantics treat
-- NULLs as distinct, so every rejected delivery appends its own audit row
-- (re-delivery of a mapping-failed payload stays visible: audit-correct).
-- One DDL statement per file.
CREATE UNIQUE INDEX ASYNC hub_notification_dedupe_uq
  ON hub_notification (system_id, external_ref, notification_id);