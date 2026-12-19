-- add-project-documents-and-notes (task 2.2): the spec-ref read index (the
-- status query reads enabled rows for the project's delivered spec refs).
CREATE INDEX ASYNC project_document_requirement_spec_idx
  ON project_document_requirement (product_specification_ref);
