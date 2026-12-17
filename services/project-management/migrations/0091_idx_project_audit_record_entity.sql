-- 0091_idx_project_audit_record_entity.sql — the entity + time index (design
-- › Data model / Q7): ``(entity_type, entity_id, recorded_at)`` serves every
-- spec'd project-management audit query — the entity's trail with a time
-- window, ``action``/``actorId``/``actorType`` as predicates over that index
-- scan (fine at showcase volumes). ``recorded_at`` is the sort key (newest
-- first via a backward scan — no DESC on the index key, m-0756). PM needs no
-- ``order_id`` index (PM entities are not order-keyed; the column is always
-- NULL). The entity-existence check (resolve entity → parent project →
-- customer scoping) rides the entity index.
CREATE INDEX ASYNC project_audit_record_entity_idx
ON project_audit_record (entity_type, entity_id, recorded_at);