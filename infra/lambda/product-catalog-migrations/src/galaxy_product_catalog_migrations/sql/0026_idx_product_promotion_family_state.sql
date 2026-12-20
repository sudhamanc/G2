-- 0026 — async index for the one-pending-per-family check and the family filter.
CREATE INDEX ASYNC idx_product_promotion_family_state
  ON product_promotion_request (family_key, state);
