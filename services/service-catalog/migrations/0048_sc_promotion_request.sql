-- 0048 — promotion requests (D3): the product-catalog shape PLUS the
-- source_type discriminator (specification | decompositionRule). Typed columns
-- for EVERY filtered field; the state / target_environment / source_type enums
-- are text + CHECK (DSQL has no CREATE TYPE). One DDL statement per file
-- (DSQL rule 9). family_key holds the service-specification family slug, or the
-- product specification version id for rule promotions (contract ›
-- PromotionRequest.familyKey).
CREATE TABLE service_catalog_promotion_request (
  id                        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  source_type               text NOT NULL
                              CHECK (source_type IN ('specification', 'decompositionRule')),
  family_key                text NOT NULL,
  source_version_id         uuid NOT NULL,
  target_environment        text NOT NULL
                              CHECK (target_environment IN ('test', 'prod')),
  state                     text NOT NULL DEFAULT 'pendingApproval'
                              CHECK (state IN ('pendingApproval', 'promoted',
                                               'rejected', 'cancelled', 'rolledBack')),
  requester_id              text NOT NULL,
  approver_id               text,
  reason                    text,
  rejection_reason          text,
  rollback_point_version_id uuid,
  applied_version_id        uuid,
  row_version               integer NOT NULL DEFAULT 0,
  created_at                timestamptz NOT NULL DEFAULT now(),
  updated_at                timestamptz NOT NULL DEFAULT now(),
  decided_at                timestamptz,
  rolled_back_at            timestamptz
);
