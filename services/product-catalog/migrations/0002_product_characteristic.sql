-- 0002_product_characteristic.sql — typed characteristic definitions (design
-- §2 / D4). value_type is a typed column with a text + CHECK enum; the value
-- constraints (allowedValues/minValue/maxValue) live in a jsonb column that is
-- NEVER filtered or indexed on (DSQL: jsonb is not indexable). Plain
-- REFERENCES without ON DELETE CASCADE — the delete path removes child rows
-- explicitly in the same transaction (design §3.4).
CREATE TABLE product_characteristic (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  specification_id uuid NOT NULL REFERENCES product_specification(id),
  name             text NOT NULL,
  value_type       text NOT NULL,
  required         boolean NOT NULL DEFAULT false,
  min_cardinality  integer NOT NULL DEFAULT 0,
  max_cardinality  integer,
  value_constraints jsonb NOT NULL DEFAULT '{}'::jsonb,
  CONSTRAINT uq_product_char_name
    UNIQUE (specification_id, name),
  CONSTRAINT ck_product_char_value_type
    CHECK (value_type IN ('string', 'integer', 'decimal', 'boolean')),
  CONSTRAINT ck_product_char_min_card CHECK (min_cardinality >= 0),
  CONSTRAINT ck_product_char_max_card
    CHECK (max_cardinality IS NULL OR max_cardinality >= 1)
);
