-- 0003 — async index on the registration state filter (design §Data model;
-- DSQL rule 6: CREATE INDEX ASYNC, one statement per file).
CREATE INDEX ASYNC idx_event_subscription_state ON event_subscription (state);