-- 0008 — async index: party_role(customer_external_id) — the PM row-filter
-- key (the delivered ICA-09 pattern; design §2/§6).
CREATE INDEX ASYNC party_role_customer_external_id_idx ON party_role (customer_external_id);
