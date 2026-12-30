-- 0039_backfill_product_order_customer.sql — DML-only, idempotent backfill of
-- each order's own customer references (scope-order-reads-to-assigned-customers
-- task 2.1; design › Data model §1). Mirrors
-- product_ordering.validation.customer_party_ids case by case: entries with
-- role 'customer'; partyOrPartyRole object id only (never the entry id), else
-- the entry id; string and non-empty only; non-object elements skipped via
-- jsonb_typeof; non-array relatedParty yields nothing via the '[]'::jsonb
-- guard. SELECT DISTINCT dedupes repeated references; a re-run is a no-op
-- (ON CONFLICT DO NOTHING). Static SQL only — no parameter markers.
INSERT INTO product_order_customer (product_order_id, customer_key, inherited)
SELECT DISTINCT
       po.id,
       CASE
         WHEN jsonb_typeof(entry->'partyOrPartyRole') = 'object'
           THEN CASE WHEN jsonb_typeof(entry->'partyOrPartyRole'->'id') = 'string'
                     THEN entry->'partyOrPartyRole'->>'id'
                END
         ELSE CASE WHEN jsonb_typeof(entry->'id') = 'string'
                   THEN entry->>'id'
              END
       END AS customer_key,
       false
FROM product_order po
CROSS JOIN LATERAL jsonb_array_elements(
  CASE WHEN jsonb_typeof(po.order_payload->'relatedParty') = 'array'
       THEN po.order_payload->'relatedParty'
       ELSE '[]'::jsonb
  END
) AS e(entry)
WHERE jsonb_typeof(entry) = 'object'
  AND entry->>'role' = 'customer'
  AND (
    CASE
      WHEN jsonb_typeof(entry->'partyOrPartyRole') = 'object'
        THEN CASE WHEN jsonb_typeof(entry->'partyOrPartyRole'->'id') = 'string'
                  THEN entry->'partyOrPartyRole'->>'id'
             END
      ELSE CASE WHEN jsonb_typeof(entry->'id') = 'string'
                THEN entry->>'id'
           END
    END
  ) <> ''
ON CONFLICT (product_order_id, customer_key) DO NOTHING;
