-- 0003_product_service_link.sql — TMF633 service-specification references
-- (design §2 / D5). The role enum is text + CHECK; the non-empty-reference
-- CHECK enforces that a link carries a non-empty id OR href. Existence
-- checking of the referenced service spec is the change-2 seam (a validation
-- hook in the link write path, not a schema change). Plain REFERENCES without
-- ON DELETE CASCADE.
CREATE TABLE product_service_link (
  id                         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  specification_id           uuid NOT NULL REFERENCES product_specification(id),
  service_specification_id   text,
  service_specification_href text,
  role                       text NOT NULL,
  created_at                 timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_product_link_role CHECK (role IN ('CFS', 'RFS')),
  CONSTRAINT ck_product_link_ref CHECK (
    (service_specification_id IS NOT NULL AND service_specification_id <> '')
    OR (service_specification_href IS NOT NULL AND service_specification_href <> '')
  )
);
