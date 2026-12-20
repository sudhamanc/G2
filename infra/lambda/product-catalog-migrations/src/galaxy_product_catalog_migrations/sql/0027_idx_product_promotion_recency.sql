-- 0027 — async index for the most-recent-promotion check (rollback) and the
-- recency-ordered collection reads.
CREATE INDEX ASYNC idx_product_promotion_recency
  ON product_promotion_request (family_key, target_environment, state, decided_at);
