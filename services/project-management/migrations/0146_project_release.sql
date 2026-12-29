-- 0146 — project_release: releases are execution batches within a rollout group
-- (add-project-hierarchy-model, design › Data model; ADR-0046). A release is
-- created pending and released by the atomic release command; state is text +
-- CHECK (no CREATE TYPE, DSQL rule 7) with the two-value pending|released enum,
-- and released_at records the release timestamp (nullable until then). One DDL
-- statement per file (DSQL rule 9).
CREATE TABLE project_release (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  rollout_group_id    uuid NOT NULL REFERENCES project_rollout_group(id),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  state               text NOT NULL DEFAULT 'pending',
  released_at         timestamptz,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_project_release_state CHECK (state IN ('pending', 'released'))
);
