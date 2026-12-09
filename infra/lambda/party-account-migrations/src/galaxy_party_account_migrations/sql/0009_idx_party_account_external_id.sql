-- 0009 — async index: party_account(external_id) (design §2).
CREATE INDEX ASYNC party_account_external_id_idx ON party_account (external_id);
