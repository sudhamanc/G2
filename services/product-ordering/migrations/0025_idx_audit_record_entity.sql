-- 0025_idx_audit_record_entity.sql — the entity + time index (design › Data
-- model / Q7): ``(entity_type, entity_id, recorded_at)`` serves every spec'd
-- product-ordering audit query — the entity's trail with a time window,
-- ``action``/``actorId``/``actorType`` as predicates over that index scan
-- (fine at showcase volumes). ``recorded_at`` is the sort key (newest first
-- via a backward scan — no DESC on the index key, m-0756). The entity-
-- existence check (row-known OR audit-known for a reject-only order) also
-- rides this index. product-ordering needs NO ``order_id`` index (its specs
-- query by entity only; the column is informational).
CREATE INDEX ASYNC audit_record_entity_idx
ON audit_record (entity_type, entity_id, recorded_at);