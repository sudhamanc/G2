-- 0028 — the newest-first report list (customer_project_id, generated_at).
-- NO sort order on the index key: DSQL rejects 'specifying sort order not
-- supported for index keys' (m-0756 platform constraint — the integration-hub
-- 0008/0011 deploy blocker). The ascending B-tree serves
-- ORDER BY generated_at DESC via backward scan.
CREATE INDEX ASYNC project_status_report_generated_idx ON project_status_report (customer_project_id, generated_at);
