-- 0032 — idempotent DML-only backfill of the five deterministic seed product
-- specification rows (add-archetype-registry, design › Data model ›
-- product-catalog migrations; › Seed catalogue). Only rows whose
-- ``archetype_code`` is still NULL are updated, so a re-run is a no-op. The
-- UUIDv5 literals equal ``product_catalog.seed.seed_ids()`` and the
-- declarations equal the ``product_catalog.seed_declarations`` constants
-- (parity asserts in tests/test_product_catalog_migrations.py). No NOT NULL /
-- VALIDATE follows (VS-ADV-1 residual).
UPDATE product_specification
SET archetype_code = CASE id
      WHEN '2649e528-4c24-5fdf-a6b7-995c8d204650' THEN 'managed-hardware-service'
      WHEN 'ee2ff0aa-fe4d-5c52-a316-25bac14436df' THEN 'dedicated-connectivity'
      WHEN 'f28e69ca-1600-53d1-87d9-ea3b831346c0' THEN 'pure-service'
      WHEN '256705ca-458a-575b-9375-62a8d53a1a21' THEN 'pure-service'
      WHEN '746a1316-da6f-526a-8211-7168825b8f79' THEN 'pure-service'
    END,
    modifiers = CASE id
      WHEN '2649e528-4c24-5fdf-a6b7-995c8d204650' THEN '[{"modifier": "billingModel", "value": "flatRecurring"}, {"modifier": "buildRequired", "value": "no"}, {"modifier": "delivery", "value": "onNet"}, {"modifier": "equipmentOwnership", "value": "rental"}, {"modifier": "highAvailability", "value": "no"}, {"modifier": "install", "value": "self"}, {"modifier": "quantitySeat", "minimum": 1, "maximum": 50}, {"modifier": "siteBound", "value": "yes"}]'::jsonb
      WHEN 'ee2ff0aa-fe4d-5c52-a316-25bac14436df' THEN '[{"modifier": "billingModel", "value": "flatRecurring"}, {"modifier": "buildRequired", "value": "no"}, {"modifier": "delivery", "value": "onNet"}, {"modifier": "highAvailability", "value": "no"}, {"modifier": "install", "value": "pro"}, {"modifier": "siteBound", "value": "yes"}]'::jsonb
      WHEN 'f28e69ca-1600-53d1-87d9-ea3b831346c0' THEN '[{"modifier": "billingModel", "value": "usage"}, {"modifier": "highAvailability", "value": "no"}, {"modifier": "quantitySeat", "minimum": 1, "maximum": 10}]'::jsonb
      WHEN '256705ca-458a-575b-9375-62a8d53a1a21' THEN '[{"modifier": "billingModel", "value": "usage"}, {"modifier": "highAvailability", "value": "no"}, {"modifier": "quantitySeat", "minimum": 1, "maximum": 10}]'::jsonb
      WHEN '746a1316-da6f-526a-8211-7168825b8f79' THEN '[{"modifier": "billingModel", "value": "usage"}, {"modifier": "highAvailability", "value": "no"}, {"modifier": "quantitySeat", "minimum": 1, "maximum": 10}]'::jsonb
    END
WHERE id IN (
      '2649e528-4c24-5fdf-a6b7-995c8d204650',
      'ee2ff0aa-fe4d-5c52-a316-25bac14436df',
      'f28e69ca-1600-53d1-87d9-ea3b831346c0',
      '256705ca-458a-575b-9375-62a8d53a1a21',
      '746a1316-da6f-526a-8211-7168825b8f79'
    )
  AND archetype_code IS NULL;
