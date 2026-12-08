-- 0010 — async index: party_account(customer_external_id) — the PM row-filter
-- key (design §2/§6).
CREATE INDEX ASYNC party_account_customer_external_id_idx ON party_account (customer_external_id);
