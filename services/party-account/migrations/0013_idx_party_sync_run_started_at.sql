-- 0013 — async index: party_sync_run(started_at) — newest-first stable
-- paging (design §2).
CREATE INDEX ASYNC party_sync_run_started_at_idx ON party_sync_run (started_at);
