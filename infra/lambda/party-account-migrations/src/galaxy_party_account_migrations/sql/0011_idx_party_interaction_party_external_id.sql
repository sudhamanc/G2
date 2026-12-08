-- 0011 — async index: party_interaction(party_external_id) — the per-party
-- retrieval path (design §2).
CREATE INDEX ASYNC party_interaction_party_external_id_idx ON party_interaction (party_external_id);
