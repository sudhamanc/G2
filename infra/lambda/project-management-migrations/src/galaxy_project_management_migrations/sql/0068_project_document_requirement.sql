-- add-project-documents-and-notes (task 2.2; design › Data model / D5): the
-- required-document configuration, keyed to product specifications. No FK on
-- product_specification_ref (product specifications live in another component;
-- the ref is validated loosely at create and resolved read-forward at status
-- time). ``enabled`` allows disabling without deleting. Read at query time —
-- never cached (the config-immediacy scenario).
CREATE TABLE project_document_requirement (
  id                        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  product_specification_ref text NOT NULL,
  document_type             text NOT NULL,
  enabled                   boolean NOT NULL DEFAULT TRUE,
  created_at                timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_project_document_requirement
    UNIQUE (product_specification_ref, document_type)
);
