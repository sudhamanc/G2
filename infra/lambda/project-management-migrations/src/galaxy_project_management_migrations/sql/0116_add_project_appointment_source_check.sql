-- 0116 — the project_appointment.source CHECK (add-appointment-flowback,
-- design › Data model › 2; the delivered 0013–0015 hub precedent). DSQL
-- requires CHECK constraints added via ALTER TABLE to use NOT VALID (the
-- constraint applies to new writes immediately; existing rows are validated
-- asynchronously by 0117 — every existing row backfills to 'native' via the
-- 0115 DEFAULT, a subset of this enum, so the async validation always
-- succeeds). One DDL statement per file.
ALTER TABLE project_appointment
  ADD CONSTRAINT ck_project_appointment_source
  CHECK (source IN ('native','external')) NOT VALID;