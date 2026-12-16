-- 0118 — the unique backstop index on the flowback match key
-- (add-appointment-flowback, design › Data model › 2; D6). Native rows carry
-- (NULL, NULL) — distinct under Postgres/DSQL unique semantics — so the index
-- constrains **external rows only** without a partial-index feature. The
-- index is a *backstop*, not the mechanism: the primary duplication guard is
-- the in-transaction match (find by (source_system_id, source_external_ref) →
-- create-or-update); OCC serialization plus this key make the residual
-- async-build-window race effect-free (the losing transaction retries,
-- re-matches the committed row and takes the update branch). One DDL
-- statement per file.
CREATE UNIQUE INDEX ASYNC project_appointment_source_ref_uq
  ON project_appointment (source_system_id, source_external_ref);