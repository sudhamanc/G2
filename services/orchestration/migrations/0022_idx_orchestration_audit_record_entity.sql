-- 0022_idx_orchestration_audit_record_entity.sql — the entity + time index
-- (design › Data model / Q7): ``(entity_type, entity_id, recorded_at)``
-- serves EVERY spec'd audit query in all three components — the entity's
-- trail with a time window, ``action``/``actorId``/``actorType`` as
-- predicates over that index scan (fine at showcase volumes; a dedicated
-- index is a cheap later addition). ``recorded_at`` is the sort key (newest
-- first via a backward scan — no DESC on the index key, m-0756).
CREATE INDEX ASYNC orchestration_audit_record_entity_idx
ON orchestration_audit_record (entity_type, entity_id, recorded_at);