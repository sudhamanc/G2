-- 0008 — the one-active-per-consumer guard (rc-3 / board m-0040): a UNIQUE
-- async index on active_consumer_guard (consumer_id while active, NULL once
-- retired). Postgres/DSQL NULL-distinct semantics allow multiple NULLs, so
-- retired rows never collide; two concurrent same-consumer registrations
-- cannot both commit — the loser violates the index and maps to 409
-- AlreadyRegistered (the check-then-insert SELECT alone is not race-safe:
-- DSQL OCC serializes same-record writes only).
CREATE UNIQUE INDEX ASYNC uk_event_subscription_active_consumer ON event_subscription (active_consumer_guard);