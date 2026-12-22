-- 0117 — async validation of the project_appointment.source CHECK
-- (add-appointment-flowback, design › Data model › 2). ALTER TABLE ASYNC …
-- VALIDATE CONSTRAINT validates the existing rows against the new enum as a
-- DSQL job (NULL rows pass the CHECK — NULL IN (…) is UNKNOWN — and the
-- idempotent backfill 0122 sets them to 'native', a subset of the enum, so
-- validation succeeds). The constraint already applies to new writes (added
-- NOT VALID in 0116). One DDL statement per file.
ALTER TABLE ASYNC project_appointment VALIDATE CONSTRAINT ck_project_appointment_source;