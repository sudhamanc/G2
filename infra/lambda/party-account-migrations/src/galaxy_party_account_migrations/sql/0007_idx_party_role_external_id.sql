-- 0007 — async index: party_role(external_id) (design §2).
CREATE INDEX ASYNC party_role_external_id_idx ON party_role (external_id);
