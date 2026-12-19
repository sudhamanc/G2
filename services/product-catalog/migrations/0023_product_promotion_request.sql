-- 0023 — promotion requests (D3): typed columns for EVERY filtered field
-- (family_key, source_version_id, target_environment, state, requester_id,
-- approver_id, reason/rejection fields, rollback_point_version_id,
-- applied_version_id). The state and target_environment enums are text + CHECK
-- (DSQL has no CREATE TYPE). One DDL statement per file (DSQL rule 9).
CREATE TABLE product_promotion_request (
  id                        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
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
