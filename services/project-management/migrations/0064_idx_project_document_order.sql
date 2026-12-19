-- add-project-documents-and-notes (task 2.1): the order collection filter
-- (GET /document?orderId=).
CREATE INDEX ASYNC project_document_order_idx ON project_document (order_id);
