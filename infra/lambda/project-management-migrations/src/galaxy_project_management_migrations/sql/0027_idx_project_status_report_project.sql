-- 0027 — the report collection filter (customer_project_id).
CREATE INDEX ASYNC project_status_report_project_idx ON project_status_report (customer_project_id);
