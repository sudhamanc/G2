-- 0115 — additive source-attribution columns on project_appointment
-- (add-appointment-flowback, design › Data model › 2; D6). Typed columns for
-- every field the ingestion path filters or matches on (DSQL rule 5):
-- ``source`` (native|external), ``source_system_id`` + ``source_external_ref``
-- (the flowback match key — one record per external appointment). DSQL does
-- NOT support NOT NULL/DEFAULT on ALTER TABLE ADD COLUMN (FeatureNotSupported
-- — the b6fba9f2 catalog precedent, m-2589), so ``source`` is added nullable
-- and the idempotent backfill 0122 sets existing rows to 'native' (NULL rows
-- pass the 0116 enum CHECK — NULL IN (…) is UNKNOWN — until it lands).
-- ``created_by`` stays text NOT NULL — the ingestion path writes ``'system:' ||
-- source_system_id`` there (a typed, non-user actor marker; the value never
-- claims to be a verified JWT sub — the consumer path is system-initiated,
-- D11). One DDL statement per file (a single ALTER, three columns).
ALTER TABLE project_appointment
  ADD COLUMN source text,
  ADD COLUMN source_system_id text,
  ADD COLUMN source_external_ref text;