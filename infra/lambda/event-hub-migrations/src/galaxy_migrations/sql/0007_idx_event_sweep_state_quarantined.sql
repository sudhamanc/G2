-- 0007 — async index for the sweeper's quarantined-row exclusion (the
-- NOT EXISTS eligibility query; design › Outbox sweeper — Starvation).
CREATE INDEX ASYNC idx_event_sweep_state_quarantined ON event_sweep_state (outbox_table, quarantined);