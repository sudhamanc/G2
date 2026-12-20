-- 0051 — async index for the one-pending-per-family check and the family filter.
CREATE INDEX ASYNC idx_sc_promotion_family_state
  ON service_catalog_promotion_request (family_key, state);
