-- 0117 — async validation of the project_appointment.source CHECK
-- (add-appointment-flowback, design › Data model › 2). ALTER TABLE ASYNC …
-- VALIDATE CONSTRAINT validates the existing rows against the new enum as a
-- DSQL job (every existing row carries the 0115 DEFAULT 'native' — a subset —
-- so it succeeds). The constraint already applies to new writes (added NOT
-- VALID in 0116). One DDL statement per file.
ALTER TABLE ASYNC project_appointment VALIDATE CONSTRAINT ck_project_appointment_source;