-- 0006 — async index: the resolution / single-reference lookup on
-- party_customer(external_id) (the uq_... index leads with system_of_record,
-- so it does not serve an external-id-only query; design §2).
CREATE INDEX ASYNC party_customer_external_id_idx ON party_customer (external_id);
