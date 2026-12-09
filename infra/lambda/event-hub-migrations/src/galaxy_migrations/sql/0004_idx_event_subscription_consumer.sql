-- 0004 — async index for the one-active-per-consumer check (consumer_id +
-- state; design §Data model).
CREATE INDEX ASYNC idx_event_subscription_consumer ON event_subscription (consumer_id, state);