-- 0012 — async index for the seam's hub_caller gate (design §3.1/§3.2 step
-- 2): the point read by client_id (enabled=true) on every /invoke and /poll.
-- client_id is not the primary key, so the read needs its own index.
-- CREATE INDEX ASYNC per DSQL rule 6.
CREATE INDEX ASYNC hub_caller_client_idx ON hub_caller (client_id);