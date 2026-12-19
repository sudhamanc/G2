-- 0039 (M11) — the customer-acceptance archive (design › Data model › M11,
-- D7). Append-only: NO UPDATE/DELETE statement exists anywhere in the code
-- and no mutation route is declared (the contract's PATCH/DELETE answer 409
-- ImmutableRecord unconditionally). The unique index 0049/M21 is the
-- one-per-project invariant. evidence_reference is an inert document reference
-- (#16 ids) — never fetched in this change.
CREATE TABLE project_customer_acceptance (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  accepted_by_user_id text NOT NULL,
  accepted_at         timestamptz NOT NULL DEFAULT now(),
  evidence_reference  text
);