-- 0012 — async index: party_interaction(order_id) — the per-order retrieval
-- path (design §2).
CREATE INDEX ASYNC party_interaction_order_id_idx ON party_interaction (order_id);
