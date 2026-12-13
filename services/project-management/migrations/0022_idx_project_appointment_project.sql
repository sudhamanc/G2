-- 0022 — the appointment collection filter (customer_project_id).
CREATE INDEX ASYNC project_appointment_project_idx ON project_appointment (customer_project_id);
