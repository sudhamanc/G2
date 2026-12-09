-- 0025 — the upcoming-appointment sort (valid_for_start).
CREATE INDEX ASYNC project_appointment_start_idx ON project_appointment (valid_for_start);
