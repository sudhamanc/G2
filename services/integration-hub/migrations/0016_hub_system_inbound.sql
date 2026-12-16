-- 0016 — the optional inbound-notification declaration on hub_system
-- (add-appointment-flowback, design › Data model › 1; D2). Nullable jsonb:
-- the declaration is never filtered, joined or sorted on (the delivered
-- auth/callback/queue config blobs follow the same treatment, 0001). Live
-- reads keep filtering deleted_at IS NULL as delivered. One DDL statement
-- per file.
ALTER TABLE hub_system ADD COLUMN inbound jsonb;