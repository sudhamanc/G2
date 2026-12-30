# ADR-0049: Order customer scoping uses a typed `product_order_customer` projection owned by product-ordering, read-only joined by service-ordering

- **Status:** Accepted
- **Date:** 2026-12-29
- **Deciders:** solution-architect (factory: scope-order-reads-to-assigned-customers, HLD stage)
- **Change:** scope-order-reads-to-assigned-customers
- **Applies to:** `product-ordering` (owner and writer), `service-ordering` (read-only consumer of the projection)

## Context

Customer-scoped reads of product orders and service orders must filter and count by the customer references of the order at read time. Today those references live only in `product_order.order_payload` (`relatedParty` entries with `role: "customer"`) and in the service order's decomposition-time `order_payload` snapshot.

Constraints:

- `jsonb` cannot be indexed in Aurora DSQL (AGENTS.md §8.4; `galaxy-dsql` rule 5), so a SQL filter or count over `order_payload` is a non-indexable scan and cannot serve paged collection totals at growth headroom.
- A product order may carry several customer references; the spec allows an order "whose customer references include an assigned customer".
- A transactional revision that carries no `relatedParty` of its own belongs to the customer of the order it supplements (`product_order_revision` link; `product-ordering` revision intake allows it). A revision that carries its own customer reference belongs to that customer.
- A service order's scope is the customer of the product order it was decomposed from, taken from that product order's **current** references at read time; the service order's own snapshot and its own `relatedParty` PATCH do not decide scope. A product-order `relatedParty` PATCH must move the product order and all its service orders together on the very next request.
- `product_order` / `order_payload` are owned by `product-ordering`; `service_order.product_order_id` (typed `text`) is owned by `service-ordering`. The shared Foundation Aurora DSQL cluster already hosts both components' tables and the `identity_*` directory that `galaxy_common.policy.authorize` reads on every decision (a sanctioned shared-cluster read pattern).
- The change's scope excludes writes, new events, new endpoints and any retry that would let a relatedParty change reach service-ordering asynchronously; scope must take effect synchronously on the next read.

## Decision

1. **New typed table `product_order_customer` owned by `product-ordering`** (migration in `services/product-ordering/migrations/`):

   ```sql
   CREATE TABLE product_order_customer (
     product_order_id uuid NOT NULL REFERENCES product_order(id),
     customer_key     text NOT NULL,
     inherited        boolean NOT NULL DEFAULT false,
     created_at       timestamptz NOT NULL DEFAULT now(),
     PRIMARY KEY (product_order_id, customer_key)
   );
   CREATE INDEX ASYNC product_order_customer_customer_idx ON product_order_customer (customer_key);
   ```

   `customer_key` is the `relatedParty` `role: "customer"` party id (`partyOrPartyRole.id`, falling back to the entry `id` — the same extraction as `product_ordering.validation.customer_party_ids`). The primary key serves every lookup by product order; the async index serves `customer_key = ANY(%s)` membership predicates for the caller's assigned customers. One row per (order, customer reference); no rows for an order with no customer reference.

2. **Rows hold the order's effective customer set**, maintained in the **same DSQL transaction** as the order write, so every read is a single indexed predicate/join and no read-time recursion is needed:
   - **accept (sync create and the async intake consumer, one accept module):** insert own customer keys (`inherited = false`) from the accepted payload; for a revision with no customer reference of its own, copy the supplemented order's rows (`inherited = true`) via `product_order_revision`; the revision link and these rows commit together.
   - **PATCH `/productOrder/{id}` (`relatedParty` present):** replace the order's rows with the recomputed keys in the same transaction as `update_order_content` (delete + insert; OCC serializes concurrent patches on the order row). If the patched order is a revision whose new `relatedParty` carries no customer reference, revert it to a copy of the supplemented order's rows. Also recopy the rows of every revision of the patched order that has `inherited = true` (discovered through `product_order_revision`; the walk is bounded and runs in the same transaction), so revisions without own references keep following the supplemented order's customer. Orders with no customer reference end with zero rows.
   - **backfill (DML-only migrations):** populate existing `product_order` rows from `order_payload->'relatedParty'` and copy inherited rows for existing revisions; idempotent (`ON CONFLICT DO NOTHING`, guarded inserts), one statement per file, applied by the existing product-ordering migrations custom resource.

3. **`product-ordering` reads its own projection:** collection filter/count `EXISTS (SELECT 1 FROM product_order_customer c WHERE c.product_order_id = po.id AND c.customer_key = ANY(%s))` (combined with the existing `state` filter and paging); item/sub-resource target customers `SELECT customer_key FROM product_order_customer WHERE product_order_id = %s`.

4. **`service-ordering` reads the projection read-only** in its own queries, joining on its typed `service_order.product_order_id`:
   - collection filter/count `EXISTS (SELECT 1 FROM product_order_customer c WHERE c.product_order_id = so.product_order_id AND c.customer_key = ANY(%s))`, combined with `state` / `productOrderId`;
   - item, cancellation and decomposition-status reads resolve the product order's effective keys with `SELECT customer_key FROM product_order_customer WHERE product_order_id = %s`; the product-order `productOrderId` filter check uses the same lookup (unknown = no rows = refused 403 for a scoped caller);
   - `service-ordering` never writes `product_order_customer`, never reads `product_order` or `order_payload`, and keeps its own `order_payload` snapshot untouched (it is data, not scope).

   This is a deliberate extension of the sanctioned shared-cluster read pattern (as `galaxy_common.policy` reads `identity_customer_assignment` and `identity_program_assignment`): the shared surface is the narrow, owner-defined projection (order id, customer key, inherited flag) — no order payload, no other column.

## Consequences

- Scope reads are indexed SQL on both components; page contents and `X-Total-Count`/`X-Result-Count` derive from the same predicate, so totals are exact for the visible set with no post-query filtering.
- A `relatedParty` PATCH and any inheriting revision move on the very next read, synchronously, without an event, a new endpoint, a simulator or an asynchronous staleness window.
- Existing orders are covered by an idempotent backfill; a missing projection row fails closed (an order appears to have no customer, so a customer-scoped caller cannot see it, while unrestricted callers still can) — it never widens access.
- **Deviation from the `galaxy-dsql` default ("never read another component's tables; use its API or events"):** the read seam is limited to one narrow projection table, documented here, owned and written only by `product-ordering`; a schema change to it is a shared-contract change requiring both components' review. `service-ordering` gets read access because the same shared DSQL cluster and IAM `DbConnectAdmin` grant already apply; no new IAM or VPC surface is added.
- Write cost: an accept or a `relatedParty` PATCH adds ≤ (customer refs) row writes plus, for a PATCH, the inherited rows of its revisions; OCC conflicts on those rows abort and retry the whole transaction with the delivered retry helper, so order content and projection can never diverge.
- `service-ordering` depends on `product-ordering`'s migrations having run; the delivered deploy order (ProductOrdering before ServiceOrdering) already guarantees this and must stay.

## Alternatives considered

- **Typed `customer_keys text[]` (or `jsonb`) column on `product_order`:** DSQL does not support stored array columns (`text[]` is runtime-only) and `jsonb` cannot be indexed; it would also put service-ordering's scope lookup on product-ordering's main table (exposing the order payload) instead of a narrow projection. Rejected.
- **Filter in SQL on `order_payload` JSON:** non-indexable scan, cannot serve indexed paged totals at headroom, and makes service-ordering read product-ordering's payload. Rejected.
- **Service-ordering calls `GET /productOrder/{id}` at read time:** an N+1 HTTP dependency per row cannot compute scoped `X-Total-Count`/paging without fetching every service order and every product order, adds a 503 coupling and new outbound calls to a read path; also forbidden for the SQL count. Rejected.
- **Service-ordering maintains its own projection fed by a new event on relatedParty PATCH:** adds a new CloudEvents type and contract (proposal: no event change), is asynchronous (violates "at read time" and the immediate-effect scenario), and needs a consumer + DLQ. Rejected.
- **Service-ordering reads the decomposition-time snapshot or its own `relatedParty`:** contradicts the spec (a product-order PATCH must move its service orders; a service-order-only PATCH must not). Rejected.
- **Materialize only at accept and recompute inheritance at read time via `product_order_revision`:** moves revision recursion and the fallback predicate into every read query in both components and duplicates it; materialized effective rows (Decision 2) keep one simple predicate. Rejected.
