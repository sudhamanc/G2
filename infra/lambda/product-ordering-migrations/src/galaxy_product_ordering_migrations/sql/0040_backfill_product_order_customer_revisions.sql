-- 0040_backfill_product_order_customer_revisions.sql — DML-only, idempotent
-- backfill of inherited rows for revisions that carry no customer reference of
-- their own (scope-order-reads-to-assigned-customers task 2.1; design › Data
-- model §1). Non-recursive CTEs walk product_order_revision at most 4 hops to
-- the nearest own-reference ancestor and copy its own keys to any revision
-- that currently has zero projection rows (a revision with its own references
-- was already populated by 0039 and is untouched). Copies with inherited =
-- true; ON CONFLICT DO NOTHING makes a re-run a no-op. Static SQL only — no
-- parameter markers.
WITH own AS (
  SELECT DISTINCT
         po.id AS product_order_id,
         CASE
           WHEN jsonb_typeof(entry->'partyOrPartyRole') = 'object'
             THEN CASE WHEN jsonb_typeof(entry->'partyOrPartyRole'->'id') = 'string'
                       THEN entry->'partyOrPartyRole'->>'id'
                  END
           ELSE CASE WHEN jsonb_typeof(entry->'id') = 'string'
                     THEN entry->>'id'
                END
         END AS customer_key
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
),
hop1 AS (
  SELECT pr.revision_order_id AS rev, pr.original_order_id AS ancestor, 1 AS depth
  FROM product_order_revision pr
),
hop2 AS (
  SELECT h.rev, pr.original_order_id AS ancestor, 2 AS depth
  FROM hop1 h
  JOIN product_order_revision pr ON pr.revision_order_id = h.ancestor
  WHERE h.depth = 1
),
hop3 AS (
  SELECT h.rev, pr.original_order_id AS ancestor, 3 AS depth
  FROM hop2 h
  JOIN product_order_revision pr ON pr.revision_order_id = h.ancestor
  WHERE h.depth = 2
),
hop4 AS (
  SELECT h.rev, pr.original_order_id AS ancestor, 4 AS depth
  FROM hop3 h
  JOIN product_order_revision pr ON pr.revision_order_id = h.ancestor
  WHERE h.depth = 3
),
ancestors AS (
  SELECT rev, ancestor, depth FROM hop1
  UNION ALL SELECT rev, ancestor, depth FROM hop2
  UNION ALL SELECT rev, ancestor, depth FROM hop3
  UNION ALL SELECT rev, ancestor, depth FROM hop4
),
candidates AS (
  SELECT a.rev AS product_order_id, o.customer_key, a.depth
  FROM ancestors a
  JOIN own o ON o.product_order_id = a.ancestor
),
nearest AS (
  SELECT c.product_order_id, c.customer_key
  FROM candidates c
  WHERE NOT EXISTS (
    SELECT 1 FROM candidates c2
    WHERE c2.product_order_id = c.product_order_id AND c2.depth < c.depth
  )
)
INSERT INTO product_order_customer (product_order_id, customer_key, inherited)
SELECT DISTINCT n.product_order_id, n.customer_key, true
FROM nearest n
WHERE NOT EXISTS (
  SELECT 1 FROM product_order_customer x
  WHERE x.product_order_id = n.product_order_id
)
ON CONFLICT (product_order_id, customer_key) DO NOTHING;
