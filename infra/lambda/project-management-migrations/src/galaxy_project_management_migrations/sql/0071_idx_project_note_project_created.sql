-- add-project-documents-and-notes (task 2.2; design › Data model): the
-- newest-first note list index. The design's DDL sketch wrote ``created_at
-- DESC``, but DSQL rejects sort order on index keys (m-0756 — the delivered
-- ``test_no_index_declares_a_sort_order`` guard); the ascending composite serves
-- the newest-first list via a backward scan, exactly like the delivered
-- status-report list.
CREATE INDEX ASYNC project_note_project_created_idx
  ON project_note (customer_project_id, created_at);
