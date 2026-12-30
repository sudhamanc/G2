# Runbook: order reads scoped to assigned customers

Operates the order-read authorization and customer scoping delivered by
`scope-order-reads-to-assigned-customers` (roadmap row 29): every product-order
and service-order read is now decided by Amazon Verified Permissions (fail
closed), and customer-scoped callers read only orders of their assigned
customers. Covers the `product_order_customer` projection, the deploy order and
rollback, assignment/role timing, the idempotent backfill and its chunking
limit, revision inheritance, refusal troubleshooting, the `containsAny`
fallback, the evidence commands, the recorded advisory wording (SV-10 / SV-11)
and the accepted limitations.

Design and decisions:
[`openspec/changes/archive/2026-12-30-scope-order-reads-to-assigned-customers/design.md`](../../openspec/changes/archive/2026-12-30-scope-order-reads-to-assigned-customers/design.md)
(Contracts, Data model, Error model, Security and IAM, Migration Plan, Test
design hooks, Docs and accepted limitations), ADR-0049
([`docs/adr/0049-order-customer-scoping-projection-and-shared-read.md`](../adr/0049-order-customer-scoping-projection-and-shared-read.md))
and ADR-0050
([`docs/adr/0050-dedicated-cedar-actions-and-permits-for-order-reads.md`](../adr/0050-dedicated-cedar-actions-and-permits-for-order-reads.md)).
Spec deltas:
[`specs/product-ordering`](../../openspec/changes/archive/2026-12-30-scope-order-reads-to-assigned-customers/specs/product-ordering/spec.md),
[`specs/service-ordering`](../../openspec/changes/archive/2026-12-30-scope-order-reads-to-assigned-customers/specs/service-ordering/spec.md),
[`specs/identity-access`](../../openspec/changes/archive/2026-12-30-scope-order-reads-to-assigned-customers/specs/identity-access/spec.md).
Threat model:
[`factory/threat-model.md`](../../openspec/changes/archive/2026-12-30-scope-order-reads-to-assigned-customers/factory/threat-model.md).
Contracts: [`contracts/openapi/product-ordering.yaml`](../../contracts/openapi/product-ordering.yaml)
(1.5.0) and [`contracts/openapi/service-ordering.yaml`](../../contracts/openapi/service-ordering.yaml)
(1.1.0). Component overview:
[`services/product-ordering/README.md`](../../services/product-ordering/README.md),
[`services/service-ordering/README.md`](../../services/service-ordering/README.md),
[`packages/py-common/README.md`](../../packages/py-common/README.md). Stack
deploy procedure: [`docs/runbooks/deploy-dev.md`](deploy-dev.md) (identity
stack, product-ordering and service-ordering sections). Demo walkthrough:
[`docs/demo/scope-order-reads-to-assigned-customers.md`](../demo/scope-order-reads-to-assigned-customers.md).
Stage 11 operator gate:
[`factory/deploy-report.md`](../../openspec/changes/archive/2026-12-30-scope-order-reads-to-assigned-customers/factory/deploy-report.md)
records the release applied 2026-12-30 (exit 0, order Identity →
ProductOrdering → ServiceOrdering) and the first live smoke run (14 PASS /
20 FAIL with findings D1–D4, all resolved: live-derived seed expectations,
fixture-tolerant Portal check, truncated Lambda-name lookup, baseline-adjusted
read latency). The final release and live smoke passed the same day (37 PASS /
0 FAIL).

## 0. Prerequisites and tokens

- The dev stacks are deployed by the operator release gate: the delivered
  deploy order is **Identity → ProductOrdering → ServiceOrdering** (section 4).
  `Galaxy-dev-Identity` carries the Cedar schema additions and five additive
  permits; `Galaxy-dev-ProductOrdering` carries the handler code and migrations
  0037–0040; `Galaxy-dev-ServiceOrdering` carries the handler code only.
- `infra/cdk-outputs.dev.json` present, valid AWS credentials
  (`aws sts get-caller-identity --profile aws-toolkit`), region `us-east-2`.
- Demo users and their passwords come from the deliveries' seeds:
  `galaxy-admin` (`galaxy/dev/identity/admin-user-password`), `galaxy-pm`
  (`galaxy/dev/identity/pm-user-password`, assigned to `customer-a` only), the
  fixture users `ops-1` (`orderOperations`), `pm-1`, `pm-2` (assigned to
  `customer-a` and `customer-b`), `pm-3` (no customer assignment) and
  `pgm-1` at `galaxy/dev/identity/fixture-<username>-password`.
  Passwords are read from Secrets Manager at run time and never printed.
- **Dev data — snapshot and drift.** The validated 2026-12-29 baseline
  snapshot was 384 product orders (60 `customer-a`, 27 `cust-1`, 17
  `customer-b`, 17 `party-acme`, 263 with no customer), 100 service orders
  (30 `customer-a`, 20 `customer-b`, 10 `cust-1`, 40 from no-customer product
  orders) and `product_order_customer` 121 own-customer rows plus inherited
  revision rows. Dev drifts as release smokes add orders: the **2026-12-30
  measured state** is **395** product orders (64 `customer-a`, 34 `cust-1`,
  17 `customer-b`, 17 `party-acme`, 263 none), **185** service orders (163 from
  no-customer product orders, 10 from `customer-a` product orders, 12 from
  `party-acme` product orders — service scope comes from the originating
  product order's current customer references), and `product_order_customer`
  **132 own rows / 0 inherited** (all 28 `product_order_revision` orders are
  revisions of no-customer orders). Treat every count as a snapshot, never a
  constant: the smoke script and the cloud-gated dev suite derive all expected
  counts at run time from live admin reads and the projection (sections 3 and
  10) — no hard-coded 384/60/30/100/121/77.
- **Dev operational rules:** dev Lambda concurrency is limited to 10 — run one
  live suite at a time and never during a release; never run
  `tests/integration/test_project_management_dev.py` against dev. Live smoke
  and performance runs are the Stage 11 operator gate and never deploy or
  destroy anything.

Shell setup for every section below (from the repo root; tokens obtained from
the seeded demo users' fixture secrets, never printed):

```bash
PO_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ProductOrdering']['ApiEndpoint'])")
PO_BASE="$PO_URL/tmf-api/productOrderingManagement/v5"
SO_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ServiceOrdering']['ApiEndpoint'])")
SO_BASE="$SO_URL/tmf-api/serviceOrderingManagement/v5"
PM_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ProjectManagement']['ApiEndpoint'])")
PM_BASE="$PM_URL/tmf-api/projectManagement/v5"
ID_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-IdentityAccess']['IdentityAccessApiUrl'])")
ID_BASE="$ID_URL/tmf-api/identityAccessManagement/v1"
WEB_CLIENT_ID=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Identity']['UserPoolClientId'])")
DSQL_ENDPOINT=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Foundation']['DsqlClusterEndpoint'])")

sign_in() { # sign_in <username> <secret-id>
  local pw
  pw=$(aws secretsmanager get-secret-value --secret-id "$2" \
    --query SecretString --output text --profile aws-toolkit --region us-east-2)
  aws cognito-idp initiate-auth --auth-flow USER_PASSWORD_AUTH \
    --client-id "$WEB_CLIENT_ID" \
    --auth-parameters USERNAME="$1",PASSWORD="$pw" \
    --query AuthenticationResult.AccessToken --output text \
    --profile aws-toolkit --region us-east-2
}

sub_of() { # sub_of <access-token>
  python3 -c 'import base64,json,sys; p=sys.argv[1].split(".")[1]; p+="="*(-len(p)%4); print(json.loads(base64.urlsafe_b64decode(p))["sub"])' "$1"
}

ADMIN_TOKEN=$(sign_in galaxy-admin galaxy/dev/identity/admin-user-password)
PM_TOKEN=$(sign_in galaxy-pm galaxy/dev/identity/pm-user-password)
OPS_TOKEN=$(sign_in ops-1 galaxy/dev/identity/fixture-ops-1-password)
PM_SUB=$(sub_of "$PM_TOKEN")
```

A read-only one-off SQL helper on the shared Foundation DSQL cluster (admin
role, IAM auth through the existing connector; reads only):

```bash
dsql_q() { # dsql_q "<read-only SQL>"
  .venv/bin/python - "$DSQL_ENDPOINT" "$1" <<'PY'
import sys
from aurora_dsql_psycopg import connect
conn = connect(host=sys.argv[1], region="us-east-2", user="admin")
conn.autocommit = True
try:
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(sys.argv[2])
        for row in cur.fetchall():
            print(row)
finally:
    conn.close()
PY
}
```

## 1. What changed

- **All eight read operations are policy-decided and fail closed** (role
  `product-ordering` TMF622; role `service-ordering` TMF641):
  `GET /productOrder`, `GET /productOrder/{id}`,
  `GET /productOrder/{id}/productOrderItemRelationship`,
  `GET /cancelProductOrder/{id}`; `GET /serviceOrder`,
  `GET /serviceOrder/{id}`, `GET /cancelServiceOrder/{id}`,
  `GET /decomposition/{productOrderId}`.
  Each read makes a collection **gate** decision (`readProductOrderData` on
  `ProductOrderCollection`, `readServiceOrderData` on `ServiceOrderCollection`)
  before any order is loaded. Single-order and sub-resource reads make a
  second **record** decision on `ProductOrder`, `ServiceOrder` or
  `ServiceOrderDecomposition` with `resource_id` and `targetCustomers` (the
  parent order's effective customer keys from the projection; the empty set
  when the order has none). Policy calls per read: 1 for a collection; 2 for a
  single/sub-resource read (gate, then record — a gate denial stops after the
  gate call); 0 for a malformed path id (404).
- **Customer-scoped callers see only their assigned customers' orders** in
  collections and on direct/sub-resource reads. `X-Total-Count`,
  `X-Result-Count` and the `state` filter count only visible orders.
  Out-of-scope reads and orders with no customer reference return `403
  Forbidden` TMF `Error` with no order data and no count headers; unknown ids
  remain `404 NotFound`.
- **Service-order scope follows the originating product order at read time**,
  through the shared `product_order_customer` projection — not the service
  order's own `relatedParty` snapshot copied at decomposition. A
  `PATCH /productOrder/{id}` of `relatedParty` therefore moves the product
  order and its service orders on the next request; a `PATCH /serviceOrder/{id}`
  of `relatedParty` does not move scope.
- **The `productOrderId` filter on `GET /serviceOrder`** for a customer-scoped
  caller resolves the named product order's current keys first: an unknown or
  out-of-scope product order produces the identical `403 Forbidden` body and
  status with no orders and no count (existence not disclosed). Unrestricted
  callers keep an empty `200` page for an unknown filter.
- **Unchanged surfaces:** `GET /auditRecord` (still `viewProductOrderData` on
  `ProductOrderAudit`; a caller holding only `customerProjectManager` is
  refused 403 even when assigned; `orderOperations` and `integrationEngineer`
  allowed; admins ride `adminFullAccess`; clients denied). All write paths and
  their authorization/state transitions, outbox events (no new event), roles,
  tables other than the new projection, both UIs (no code change), machine
  callers (unchanged `GALAXY_AUTH_AUDIENCE` lists plus the `orderReadClient`
  permit), and MCP/agents (no order-read tools exist). No new endpoint, field,
  role, secret, env var, feature flag, queue or always-on resource.
- **Projection maintenance is inside the existing write transactions:** sync
  REST accept and the async SQS consumer (shared accept module) write the
  order's own rows, or copy the supplemented order's rows for a revision with
  no customer reference of its own; `PATCH relatedParty` replaces/clears the
  order's rows and recopies its inheriting revisions (section 6).

Read decision flow (both components):

```mermaid
flowchart TD
    A["GET read (valid JWT required; 401 otherwise)"] --> B["Parse/validate: paging, state, fields, UUID<br/>400 InvalidInput / 404 NotFound, 0 policy calls"]
    B --> C["Gate: authorize(read*OrderData, *Collection)"]
    C -->|deny| D["403 Forbidden, audit request.denied<br/>no order load"]
    C -->|VP or directory unavailable| E["503 PolicyServiceUnavailable<br/>audit request.unavailable, no order load"]
    C -->|allow| F{"Single or sub-resource?"}
    F -->|"collection"| G["scope = customer_scope_for_reads()<br/>None: existing SQL; []: 200 0/0<br/>else scoped count + page"]
    F -->|"single/sub-resource"| H["Load target + effective customer keys<br/>unknown -> 404 NotFound"]
    H --> I["Record: authorize(read*OrderData, record type,<br/>resource_id, targetCustomers)"]
    I -->|deny| J["403 Forbidden, audit request.denied<br/>loaded rows discarded, no data"]
    I -->|unavailable| K["503 PolicyServiceUnavailable<br/>no data"]
    I -->|allow| L["200 with data (fields= applied)"]
```

## 2. Who is customer-scoped (and who is unrestricted)

One definition, enforced by the Cedar permits in `infra/lib/identity-stack.ts`
and by the shared `galaxy_common.order_scope` predicate used for the SQL row
filter:

| Caller | Read access |
|---|---|
| User holding `customerProjectManager` or `programManager` and **none** of `admin`, `orderOperations`, `integrationEngineer`, `internalReadOnly` | **Customer-scoped.** Product and service orders whose effective customer keys include one of the caller's assigned customers. A `programManager` gets **own assignments and the supervised union** (the delivered `galaxy_common.directory.customer_scope`: the program manager's own customer assignments unioned with the customers of the project managers it supervises). Orders with no customer reference are hidden from collections and refused 403 on direct reads. A scoped caller with no assignments gets an empty `200` page (`X-Total-Count` 0, `X-Result-Count` 0) and 403 on every direct read. |
| User holding any of `admin`, `orderOperations`, `integrationEngineer`, `internalReadOnly` — including a mixed role such as `customerProjectManager` + `orderOperations` | **Unrestricted.** All orders, including orders with no customer reference. |
| User holding neither scoped role (for example `catalogManager`) | **Unrestricted.** |
| M2M `Client` principal | **Unrestricted.** The registered-system boundary is the unchanged `GALAXY_AUTH_AUDIENCE` lists; the new `orderReadClient` permit allows the same callers. |

Role identifiers are the exact camelCase values above. The Cedar permit set
in `identity-stack.ts` is additive: actions `readProductOrderData` and
`readServiceOrderData`; resource types `ProductOrderCollection`,
`ServiceOrderCollection`, `ServiceOrderDecomposition` (plus the existing
`ProductOrder` and `ServiceOrder`); five permits `orderReadUnrestricted`,
`orderReadScopedCollections`, `orderReadScopedProductOrderRecord`,
`orderReadScopedServiceOrderRecord`, `orderReadClient` (policy count 13 → 18,
role-keyed 11 → 15, `action ==` 10 → 12, schema actions 52 → 54). The policy
store's `validationSettings.mode` stays `OFF`. `viewProductOrderData`,
`productOrderAuditReadAccess`, `adminFullAccess` and every existing permit are
byte-identical; no Cedar policy was added to `product-ordering-stack.ts`,
`service-ordering-stack.ts` or `identity-access-stack.ts`.

## 3. The `product_order_customer` projection and inspection

| Property | Value |
|---|---|
| Table | `product_order_customer(product_order_id uuid NOT NULL REFERENCES product_order(id), customer_key text NOT NULL, inherited boolean NOT NULL DEFAULT false, created_at timestamptz NOT NULL DEFAULT now())`, primary key `(product_order_id, customer_key)`, no `id` column, no `ON DELETE CASCADE` |
| Index | `product_order_customer_customer_idx` (`CREATE INDEX ASYNC` on `customer_key`) — the only index |
| Owner / writer | `product-ordering` only: accept (sync REST and async SQS through the shared accept module), `PATCH relatedParty`, migrations 0037–0040 |
| Reader | `product-ordering` (own reads) and `service-ordering` **read-only** join on `c.product_order_id::text = service_order.product_order_id` and `c.customer_key = ANY(%s)`. `service-ordering` never writes the table and never reads `product_order` or `order_payload`. |
| Meaning | Each row is an effective customer key of the order: an own reference from the order's stored `relatedParty` (`role: customer`, id at `partyOrPartyRole.id` when `partyOrPartyRole` is an object, else the entry `id`; non-empty string only; a non-array `relatedParty` yields none), `inherited = false`; or a copy of the supplemented order's current keys for a revision with no customer reference of its own, `inherited = true`. No rows means the order has no customer. |
| Consistency | Written in the same DSQL transaction as the order write; order content and projection commit or roll back together (OCC conflicts on the order/write transaction are retried by the existing helper, ≤5 attempts with jittered backoff). No event, queue or outbox row is involved. A schema change to this table is a shared-contract change (ADR-0049). |

Inspect it (read-only queries through the `dsql_q` helper from section 0):

```bash
# Own-customer rows (every order carrying a customer reference) and all rows
# (own + inherited revision rows):
dsql_q "SELECT count(*) FROM product_order_customer WHERE inherited = false"
dsql_q "SELECT count(*) FROM product_order_customer"

# Inherited rows — revisions with no own reference whose supplemented order has
# effective customers (0 on current dev):
dsql_q "SELECT count(*) FROM product_order_customer WHERE inherited = true"

# All delivered product orders — compare with the own count above to derive the
# customer-bearing orders without a fixed constant:
dsql_q "SELECT count(*) FROM product_order"

# Rows of one order — customer_key, inherited flag, created_at:
dsql_q "SELECT customer_key, inherited, created_at FROM product_order_customer WHERE product_order_id = '<product-order-uuid>' ORDER BY customer_key"

# Orders that currently have no effective customer (hidden from customer-scoped callers):
dsql_q "SELECT po.id FROM product_order po WHERE NOT EXISTS (SELECT 1 FROM product_order_customer c WHERE c.product_order_id = po.id)"

# Service orders whose product order currently has no effective customer:
dsql_q "SELECT count(*) FROM service_order s WHERE NOT EXISTS (SELECT 1 FROM product_order_customer c WHERE c.product_order_id::text = s.product_order_id)"

# Migration ledger for the four new migrations (expect four rows):
dsql_q "SELECT version, applied_at FROM schema_migrations WHERE version IN ('0037_product_order_customer', '0038_idx_product_order_customer_customer_idx', '0039_backfill_product_order_customer', '0040_backfill_product_order_customer_revisions') ORDER BY version"
```

**Expected:** `own` equals the number of product orders that carry a customer
reference — derive it at run time from the admin product-order read (count the
orders with at least one `relatedParty` `role: customer` id), never from a
fixed constant: **132 on 2026-12-30** (121 at the 2026-12-29 baseline snapshot).
`total ≥ own`; the difference is inherited revision rows (revisions without an
own reference whose supplemented order has effective customers) — **0 on
current dev**, because all 28 revisions are revisions of no-customer orders.
Zero own rows means the backfill did not run or the cluster is empty; a single
order's rows are its effective keys with `inherited = true` only for revision
copies. The migration ledger carries the four versions once the
ProductOrdering stack's migration custom resource has applied them.

## 4. Deploy order and rollback

**Order (delivered; enforced by the release gate):**

1. **`Galaxy-dev-Identity`** — Cedar schema actions/types and the five
   additive permits. With handlers still auth-only, this deployment changes no
   endpoint behavior.
2. **`Galaxy-dev-ProductOrdering`** — handler code plus migrations 0037–0040
   applied in version order by the existing migrations custom resource. The
   bundled SQL changes, so the custom resource's `contentHash` re-invokes the
   idempotent runner (bundle: 42 files = 40 migrations + 2 outbox; 25 DDL
   statements; 18 async-index waits; handler `applied: 42`). The backfill fills
   existing orders and inherited revision rows in the same deploy.
3. **`Galaxy-dev-ServiceOrdering`** — handler code only (no migration, no
   env/IAM/audience change). Its reads join `product_order_customer`, which
   exists because ProductOrdering deploys first.
4. Contracts/clients ride the same changes: `product-ordering.yaml` 1.5.0 and
   `service-ordering.yaml` 1.1.0 add `403`/`503` TMF `Error` responses to the
   eight read operations; `packages/api-clients` was regenerated; no AsyncAPI
   change.

No new resource, env var, IAM grant, audience entry, secret, queue, alarm or
scheduler is introduced. `infra/lib/product-ordering-stack.ts`,
`infra/lib/service-ordering-stack.ts` and `infra/lib/identity-access-stack.ts`
carry no wiring change (`GALAXY_VP_POLICY_STORE_ID`,
`verifiedpermissions:IsAuthorized` on `policyStoreArn` and the DSQL grants were
already present). The Stage 11 release is the single operator command run by
the release gate (`node scripts/release.mjs apply --target=dev`) after the code
and security reviews PASS; never a direct `cdk deploy`. The 2026-12-30 release
applied exit 0 in this order (29 stacks, `Galaxy-dev-Foundation` unchanged;
see `factory/deploy-report.md`).

**Rollback guidance:**

- The schema, backfill and Cedar policies are **additive**. Migrations 0037–0040
  and the backfill are idempotent and safe to re-run.
- Roll back individual component stacks only for a non-security defect. If the
  ProductOrdering or ServiceOrdering stack is rolled back, the new table and
  rows may remain (additive-safe for data).
- **Never re-enable auth-only reads as a "rollback".** Reverting the handler
  code restores the OM-SEC-02 gap (every customer's orders readable by any
  project manager) and is a security regression, not a rollback option.
- If the Identity stack is rolled back while the handlers still call
  `readProductOrderData` / `readServiceOrderData`, the decisions fail closed:
  expect 403/503 on every order read until Identity is redeployed. Keep the
  deploy order Identity → ProductOrdering → ServiceOrdering on every release.
- No downtime: read paths change behavior on deploy; writes and events are
  unchanged.

## 5. Assignment and role timing

- **Assignment changes take effect on the very next request.** Customer
  assignments (`identity_customer_assignment`) and program-manager supervision
  (`identity_program_assignment`) are read at decision time with no cache.
  Adding or removing an assignment needs no redeploy and no token refresh.
- **Role changes need a fresh token.** Roles come from the Cognito
  `cognito:groups` claim; a user whose group membership changed must sign in
  again before the new role takes effect.
- **Validator note (TM-04):** assignment creation rejects an empty or unknown
  customer key with `400 InvalidInput` and writes no row; duplicate assignment
  is `409 Conflict`. No assignment row ever carries an empty customer key.

Admin levers (audited like any admin change):

```bash
# List a user's customer assignments (admin):
curl -s "$ID_BASE/customerAssignment?user=$PM_SUB" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq '.[] | {id, customer: .customer.id}'

# Add an assignment (201) — applies to the next policy decision:
curl -s -X POST "$ID_BASE/customerAssignment" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"user": {"id": "'"$PM_SUB"'"}, "customer": {"id": "customer-b"}}' \
  | jq '{id, customer: .customer.id}'

# Remove an assignment (204) — revokes that customer on the next request:
curl -si -X DELETE "$ID_BASE/customerAssignment/<assignment-id>" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Idempotency-Key: $(uuidgen)" | head -1
```

**Expected:** create `201`, delete `204`; the caller's next list or direct
read reflects the change. Supervision (`GET/POST /programAssignment`) behaves
the same way for a program manager's scope (own assignments and the supervised
union).

## 6. Backfill re-run and the 3,000-row chunking limit

**Migrations.** `0039_backfill_product_order_customer.sql` inserts each order's
own customer references (`inherited = false`); `0040_backfill_product_order_customer_revisions.sql`
inserts inherited rows for revisions that currently have zero projection rows
(nearest own-reference ancestor, non-recursive CTEs, at most 4 hops).
Both are DML-only and idempotent (`ON CONFLICT (product_order_id, customer_key)
DO NOTHING`; 0040 copies only where no row exists), so a re-run adds nothing for
rows already present.

**Re-running.** The migration runner records each file once in
`schema_migrations` and skips applied versions, so a plain redeploy does not
re-run 0039/0040 (and the custom resource only re-invokes when its
`contentHash` changes). To re-run the idempotent backfill, apply the same
statements directly against the shared DSQL cluster, each in its own
transaction, in order (0039 then 0040) — or restrict 0039 to a single order by
adding `AND po.id = '<product-order-uuid>'` to its `WHERE`, and target one
revision by copying its supplemented order's keys the same way. For a
single revision with a zero-row gap, the runtime `PATCH relatedParty` on its
parent is the simplest fix (section 7: full-graph recopy).

**3,000-row transaction bound (DSQL).** A transaction may modify at most
3,000 rows. The single `INSERT … SELECT` in 0039 (and the revision rows in
0040) is sized for the showcase data — the 2026-12-29 baseline snapshot was
384 orders with 121 own rows; the 2026-12-30 measured state is 395 orders with
132 own rows and 0 inherited (counts grow as release smokes add orders and are
derived at run time, see section 0) — and is far below the bound. On a
populated cluster whose customer-bearing rows exceed 3,000 at upgrade time, the
statement fails
atomically — nothing partially written and the version is not recorded in the
ledger — and the fix is bounded id-range chunking:

1. Pick an id range over `product_order.id` (UUID order).
2. Apply the same `INSERT … SELECT` as the migration, with an added
   `AND po.id >= '<lower-uuid>' AND po.id < '<upper-uuid>'` predicate, in its
   own transaction per batch, so each batch modifies ≤ 3,000 rows.
3. Repeat with the next range until no orders remain (check
   `SELECT count(*) FROM product_order` against the batch covers).
4. Re-run 0040 after 0039 completes; it is also idempotent, so any batch can be
   repeated safely if a failure interrupts the loop.

There is no runner change for this: the bounded batches are the operator fix,
recorded in whichever migration is applied (see design › Data model §1,
accepted limitation 4).

## 7. Revision inheritance

- **Customer attribution** is the order's stored `relatedParty` entries with
  `role: customer` (id at `partyOrPartyRole.id` when it is an object, else the
  entry `id`; non-empty string only; non-array `relatedParty` yields none).
- **A revision with its own customer reference** belongs to that customer and
  owns its projection rows. **A revision with no customer reference of its
  own** belongs to the customer of the order it supplements and inherits its
  keys. A revision of a no-customer order has zero rows and stays hidden from
  customer-scoped callers.
- **Inheritance is decided from the revision's stored `order_payload`**
  (`validation.customer_party_ids`), not from how many projection rows it
  currently has: a zero-row revision with no customer reference of its own is
  still an inheriting revision (TM-01). A parent `PATCH relatedParty` that
  gives a no-customer order a customer populates its zero-row revision and its
  inheriting descendants in the same transaction; clearing the parent's
  references clears every inheriting descendant to zero rows.
- **Runtime accept:** a revision with no own references copies the supplemented
  order's current projection rows (`inherited = true`) in the same transaction
  — any depth, because it copies the direct parent's current rows.
- **Runtime `PATCH relatedParty`:** recopies the **full** revision graph from
  the patched order (`product_order_revision`, visited set, **no depth cap**):
  every inheriting revision (zero-row ones included) is recopied; a revision
  with its own references is left untouched and stops propagation to its
  descendants. A PATCH that does not touch `relatedParty` leaves the projection
  untouched. The PATCH is allowed only while the order is `acknowledged` or
  `inProgress` (else `409 StateConflict`); it emits no event (the date-only
  `ProductOrderAttributeValueChangeEvent` is unchanged).
- **Static backfill 0040 covers 4 hops only.** A legacy revision chain deeper
  than 4 hops present at upgrade time is not covered by 0040; it fails closed
  (hidden from customer-scoped callers, never widened) until the next runtime
  `PATCH relatedParty` on its parent recopies the full inheriting graph (or a
  new revision accepted under it copies its direct parent's current rows). Re-
  running 0040 fills revisions with zero rows whose own-reference ancestor is
  within 4 hops; it cannot extend a deeper chain.

## 8. Troubleshooting: 403 vs 404 vs 503 vs 500

| Status / reason | Meaning | What to check / fix |
|---|---|---|
| `400 InvalidInput` | Malformed `productOrderId` (decomposition path or `serviceOrder?productOrderId` filter) or schema violation (paging bounds, `state`, `fields=`, item filter). Validation runs before any policy call: **0 policy calls, no audit row**. | Fix the request; no policy or data issue. |
| `404 NotFound` | Unknown order, cancellation, decomposition run or malformed path id (a non-UUID path id is 404 with **0 policy calls**). | Check the id; an existing-but-out-of-scope order is 403, not 404 (except the `productOrderId` filter, which is 403 for both unknown and out-of-scope). |
| `403 Forbidden` `{"code":"403","reason":"Forbidden","status":"403"}` | Policy deny: collection gate deny, record deny (out-of-scope customer or order with no customer reference), scoped `productOrderId` filter naming an unknown/out-of-scope product order, or a PM on `GET /auditRecord`. Body has TMF `Error` keys only; no order data; no `X-Total-Count`/`X-Result-Count`; `X-Correlation-Id` echoed. | Check the caller's roles (a mixed role is unrestricted) and `GET $ID_BASE/customerAssignment?user=<sub>`; check the order's rows in `product_order_customer` (no rows = no customer, hidden by design); check whether the product order's references were changed by `PATCH relatedParty`. Audit row: `request.denied`, outcome `denied`, target `ProductOrderCollection` / `ServiceOrderCollection` / `ProductOrder:<order-id>` / `ServiceOrder:<service-order-id>` / `ServiceOrderDecomposition:<product-order-id>`, actor caller subject, correlation id. |
| `503 PolicyServiceUnavailable` `{"code":"503","reason":"PolicyServiceUnavailable","status":"503"}` | The **decision context** could not be resolved: Verified Permissions timeout/throttling/error (3 s timeout, no retry), the identity-directory read inside `authorize()` failing, the handler-side scope lookup (`order_scope.customer_scope_for_reads`) failing, or `GALAXY_POLICY_FORCE_FAIL=true` (test-only, never set in dev). Never a 200 or partial data. | Permanent failure ⇒ no order data and no order-load SQL after a gate outage. Audit: `request.unavailable`, outcome `failed` when the directory (and the audit write) works; a **handler-side scope lookup failure writes no audit row** (the directory holding the audit row is the one that failed). Check Verified Permissions and the shared DSQL directory reachability, and confirm `GALAXY_POLICY_FORCE_FAIL` is absent (it must be unset on dev). |
| `503 ServiceUnavailable` `{"code":"503","reason":"ServiceUnavailable","status":"503"}` | The **order store** (DSQL) failed: the load/projection read transaction, OCC retries exhausted, connection loss. Distinct from `PolicyServiceUnavailable`; safe to retry. | Check the shared Foundation DSQL cluster and the `product_order_customer` table (section 3). |
| Contained `500 InternalServerError` `{"code":"500","reason":"InternalServerError","message":"Internal service error"}` (no `status` field) | The **deny/503 audit write itself failed** (inside `authorize()` or `policy.record_denial`), e.g. a DSQL outage on `identity_audit_entry`. The request **stays denied**: the audit row is lost and no order data is returned. | Do not treat this as a policy allow. Retry after the audit store recovers; check `identity_audit_entry` writes and DSQL health. |
| `500` on service-order reads right after a deploy | Deploy-order regression: `Galaxy-dev-ServiceOrdering` deployed before `Galaxy-dev-ProductOrdering`, so `product_order_customer` does not exist. | Redeploy in the order Identity → ProductOrdering → ServiceOrdering; re-run the smoke gate. |
| `401 Unauthorized` / `MissingToken` / `InvalidToken` | Missing or invalid access token (handler authentication, unchanged). | Sign in again; no policy call was made. |

Audit correlation and inspection (read-only queries via `dsql_q`):

```bash
# Every denial/unavailability audit row for one request (X-Correlation-Id echoed on the response):
dsql_q "SELECT created_at, actor, actor_kind, action, target, outcome, correlation_id FROM identity_audit_entry WHERE correlation_id = '<x-correlation-id>' ORDER BY created_at DESC LIMIT 20"

# Recent order-read refusals across callers:
dsql_q "SELECT created_at, actor, action, target, outcome, correlation_id FROM identity_audit_entry WHERE action IN ('request.denied', 'request.unavailable') AND (target LIKE 'ProductOrder%' OR target LIKE 'ServiceOrder%') ORDER BY created_at DESC LIMIT 50"
```

**Expected:** one `request.denied`/`request.unavailable` row per refusal with
the request's correlation id, target format `resource` or `resource:<id>`, and
caller subject; **success reads write no audit row**. Refusal logs carry only
`action`, `target` (`resource[:id]`), `principal` (caller subject) and the
correlation id — never order payload, items, `relatedParty`, customer keys,
`assignedCustomers`/`targetCustomers` values, external ids or tokens. The
logged policy exception includes `exc_info` (AWS client error only, never the
context map).

## 9. The `containsAny` verification and the no-sentinel fallback

The two scoped record permits decide an order's visibility with
`context has targetCustomers && context.assignedCustomers.containsAny(context.targetCustomers)`.
Real Verified Permissions `containsAny` was **verified live on 2026-12-30:
5/5 PASS** in the Stage 11 smoke (`scripts/smoke_scope_order_reads.py`,
TM-04 assertions, recorded in `factory/deploy-report.md`):

- an assigned multi-customer target set (`customer-a` assigned, target
  `customer-a` + `customer-b`) → **ALLOW**;
- a disjoint target set (`customer-b`) → **DENY**;
- the empty target set (`{"set": []}`, no `""` sentinel) → **DENY**;
- a mixed-role user (`customerProjectManager` + `orderOperations`) on a
  disjoint target set → **ALLOW**;
- a `Client` principal on a disjoint target set → **ALLOW**.

The `_CONTAINS_ANY = False` fallback was **not invoked** and no fallback
routing is needed; it stays documented below in case a future policy-store
engine rejects the operator. The local `--self-check` exercises the assertion
set against an in-process fake, not against Verified Permissions.

**Fallback if the engine rejects `containsAny`:** a one-constant code switch,
not configuration —

- set `_CONTAINS_ANY = False` in
  `packages/py-common/src/galaxy_common/order_scope.py`; the item-decision
  helper then loops over the sorted distinct customer keys with
  `targetCustomer` (first ALLOW returns; a first 503 propagates immediately; all
  deny re-raises the last 403), and the two record permits in
  `identity-stack.ts` switch to
  `context has targetCustomer && context.assignedCustomers.contains(context.targetCustomer)`.
- **No `""` sentinel is used.** For an empty target set the helper makes exactly
  one `authorize` call with **no** `targetCustomer` key and no `targetCustomers`
  key: the fallback permit's `context has targetCustomer` guard is false, so a
  scoped caller is denied (403, audited `request.denied`) while unrestricted
  and Client callers still allow. Assignment creation rejects empty/unknown
  customer keys (`400 InvalidInput`), and the seeded customer keys are non-empty.
- Cost note: the fallback makes up to N decisions per item read (N = distinct
  customer keys, typically 1) and up to N denied audit rows on a deny. Route the
  switch to `backend-developer` and re-run the smoke.

## 10. Evidence commands

Local checks (run from the repo root):

```bash
# Product-ordering migration bundle parity, counts (42 files / 25 DDL / 18 waits / applied 42) and SQL-text checks:
uv run --directory infra/lambda/product-ordering-migrations pytest tests -q
# Service-ordering bundle unchanged:
uv run --directory infra/lambda/service-ordering-migrations pytest tests -q
# Migrations 0037–0040 shape and idempotence:
uv run pytest services/product-ordering/tests/test_product_ordering_migrations.py -q
# Shared order-scope predicate and authorize() extension:
uv run pytest packages/py-common/tests/test_order_scope.py packages/py-common/tests/test_policy.py -q
# Component suites (including their read-scoping suites):
uv run pytest services/product-ordering/tests -q
uv run pytest services/service-ordering/tests -q
uv run pytest services/identity-access/tests -q
# Contract lint:
npx --yes @redocly/cli lint contracts/openapi/product-ordering.yaml contracts/openapi/service-ordering.yaml
# Change validation:
npx openspec validate scope-order-reads-to-assigned-customers --strict
# Offline smoke self-check (in-process fake API, no network, no AWS):
.venv/bin/python scripts/smoke_scope_order_reads.py --self-check
```

**Expected:** bundle tests 13 / 11 passed; migration tests 45 passed; the
component suites green; Redocly reports 0 errors and 0 warnings; validation
reports the change valid; the self-check prints 56 `PASS` lines (legs and
controls, including the D1 dynamic-seed, D2 Portal-linked, D3 Lambda-name and
D4 baseline-adjusted controls) and ends `smoke self-check PASS` (exit 0).

Stage 11 operator gate (live, after the release — do not run during a release;
one live suite at a time; dev Lambda concurrency 10):

```bash
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_scope_order_reads.py
```

**Expected:** every line `PASS`, exit 0, with the live legs recorded in
`factory/deploy-report.md`. The script derives every expected count at run
time from live admin reads and the projection — no fixed snapshot:

- live-derived seed expectations: the admin product-order read is paged
  through and grouped by `relatedParty` `role: customer`; service orders are
  resolved through their originating product order's effective customer
  references; `product_order_customer` own rows = the customer-bearing orders
  and inherited rows = revisions without own references whose supplemented
  order has customers (measured 2026-12-30: **395** product orders
  64/34/17/17/263, **185** service orders, projection **132 own / 0 inherited**
  — reported as info; the semantic invariants must hold);
- `galaxy-pm` (assigned to `customer-a`): product list total = the live
  `customer-a` subset (**64** on 2026-12-30; 60 at the 2026-12-29 baseline),
  page 1 = 50 items with every item `customer-a`, `offset=50` page = the
  remainder (**14** today); `GET /productOrder/{po-a}` 200; `po-b` and `po-n`
  403 TMF `Error` with no order data and no count headers; service-order list
  total = the service orders whose product order currently carries `customer-a`
  (**10** today; 30 at the baseline);
- admin and `orderOperations` product/service totals and the service-ordering
  M2M Client totals all equal the admin-derived all-order counts (**395**
  product / **185** service today);
- `auditRecord` PM 403, `orderOperations` 200; Portal-linked reads: a
  `customer-a` project's milestone-linked order ids classified from admin reads
  as in-scope (200 for `galaxy-pm`) or unknown/no-customer (404/403 TMF
  `Error`) — 26 linked on 2026-12-30, 12 in scope and 14 unknown/no-customer;
  the customer-a umbrella/child fixture counts are recorded as info (0 on
  current dev — absence never fails by itself);
- `GALAXY_POLICY_FORCE_FAIL` and `GALAXY_CEDAR_TARGET_ANY_MODE` absent on both
  ordering API Lambdas, located via CloudFormation `describe_stack_resources`
  with a truncated-prefix Lambda-name fallback (CDK truncates Lambda names to
  64 characters; the first live run's name-match bug was D3);
- real Verified Permissions `containsAny` assertions **5/5 PASS** (section 9);
- performance measurement: one warm-up and ≥ 30 measured requests per shape
  (product collection `limit=50`, product collection `limit=1000`, product
  single order, product item relationships, service collection `limit=50`,
  service single order), compared on **baseline-adjusted** p50/p95 (below):
  collection adjusted p50 ≤ 200 ms, adjusted p95 ≤ 600 ms at `limit=50`,
  ≤ 1000 ms at `limit=1000`; single/sub-resource adjusted p50 ≤ 150 ms,
  adjusted p95 ≤ 500 ms.

**Baseline-adjusted latency (deploy finding D4).** The sync read latency NFRs
are budgets on **service** latency, not on the operator host's API Gateway /
network round trip. In the same run the smoke measures an unauthenticated
baseline per ordering API host (a 401 `GET` to the same collection URL host;
1 warm-up + ≥ 30 samples, `baseline_p50` = its median), adjusts every sample
`adjusted = max(0, sample_ms − baseline_p50)`, and compares the **adjusted**
p50/p95 with the budgets; raw client round-trip p50/p95, baseline p50/p95 and
adjusted p50/p95 are recorded alongside. The first live run compared raw round
trips and missed p50 on all six shapes because the 2026-12-30 operator-host
baseline is ~137 ms — raw collection p50 ~245 ms → adjusted ~108 ms; raw
single-order and item-relationship p50 ~183–185 ms → adjusted ~46–48 ms; raw
p95 is within every budget. Handler-added latency is ~46 ms single / ~108 ms
collection. The design NFRs were updated to this baseline-adjusted definition
(D4, board m-4883), and the smoke `--self-check` covers both an adjusted pass
and an adjusted fail case. The live re-run records the final numbers.

The smoke discovers `po-a`/`po-b`/`po-n` from the existing admin seed and
submits no order, so it needs no CPQ simulator `targetUrl` repoint (if an order
submit is ever added, it must point the CPQ `targetUrl` at ProductOrdering and
restore it afterwards, as the PM smoke script does). The live smoke uses the
existing seed users and reads passwords/secrets at run time; it never deploys
or destroys anything. Contract and security suites (test stage) use the
commands in design › Test design hooks.

## 11. Advisory wording recorded for archive (SV-10, SV-11)

These are wording clarifications recorded by the spec validator (minor,
non-blocking). They do not change behavior; the specs are synced at archive and
are not edited by the docs stage.

- **SV-10 — audit-history phrasing.** The audit-history requirement for
  `GET /auditRecord` is to be archived as "**a caller holding only
  `customerProjectManager`** MUST be refused" rather than "a customer project
  manager MUST be refused". Reason: the delivered `viewProductOrderData` permit
  on `ProductOrderAudit` grants `orderOperations` and `integrationEngineer`,
  and admins ride `adminFullAccess`; under the new mixed-role precedence a
  caller holding `customerProjectManager` **and** `orderOperations` is
  unrestricted. A caller holding only `customerProjectManager` is refused 403
  even when assigned to the order's customer — unchanged behavior. The older
  `identity-access` statement "A customer project manager sees only assigned
  customers' data" is not MODIFIED; the new order-read definition explicitly
  governs order reads.
- **SV-11 — program-manager scope wording.** The archive wording is "**own
  assignments and the supervised union**": a program manager's scope is the
  program manager's own customer assignments unioned with the customers of the
  project managers it supervises (the delivered
  `galaxy_common.directory.customer_scope`), not the supervised union alone.
  No scenario expectation changes.

## 12. Accepted limitations

1. **`relatedParty` PATCH on a project-linked order (out of scope).** The write
   path is unchanged and does not reconcile a project's customer with its
   linked order's customer references. The Project Portal `HierarchyPanel`
   keeps reading `GET /productOrder/{id}` for a project's umbrella and child
   orders under the precondition that those orders carry the project's customer
   (project creation requires a resolvable customer and child intake requires
   customer intersection, so the reads stay 200 for the assigned PM). If a
   project-linked order's customer reference is patched to another customer,
   the original project manager receives 403 from the Portal read while the
   project stays with the original customer. No write or UI change is made.
   On current dev the customer-a project's linked orders are mostly unknown or
   no-customer (see item 10), so the panel surfaces its existing error state
   until every linked order carries the project's customer.
2. **No customer search filter, search attributes, Studio Orders/Umbrella pages
   or order contents** (roadmap rows 30 and 31). This change adds no filter
   parameter, no screen and no column. If a customer filter is added later
   (row 30), it is expected to follow the same scoping and refuse an unassigned
   customer with 403.
3. **No event / no staleness window.** Scope is applied transactionally to the
   projection and read at decision time; no event is published for a scope
   change (the existing date-only `ProductOrderAttributeValueChangeEvent` is
   unchanged; `PATCH relatedParty` emits no event). There is no sync job to run
   and nothing to poll.
4. **Backfill bounds.** The single-statement DML backfill is sized for existing
   data — the 2026-12-29 baseline snapshot was 121 own rows; the 2026-12-30
   measured state is 132 own rows / 0 inherited for 395 orders (section 0;
   counts grow as release smokes add orders and are derived at run time); a
   populated cluster above the DSQL 3,000-row transaction limit needs the
   documented id-range chunking
   (section 6). Revision chains deeper than 4 hops are not covered by the
   static backfill; runtime accept copies the direct parent's current rows at
   any depth and runtime PATCH recopies the full revision graph with no depth
   cap, so a deeper legacy chain is corrected by the next PATCH of its parent.
   A missed row fails closed (hidden from scoped callers, never widened).
   Zero-row no-own-reference revisions inherit under the payload rule and are
   populated by a parent PATCH (TM-01).
5. **Service-ordering deploy order.** Service-ordering's reads depend on
   `product_order_customer` existing; ProductOrdering deploys before
   ServiceOrdering (the delivered order). A deploy-order regression surfaces
   as a 500 on service-order reads and the smoke gate catches it (section 8).
6. **Policy placement and validation OFF.** The order-read permits live in
   `infra/lib/identity-stack.ts` (one rule for both components; the policy
   store's `validationSettings.mode` stays `OFF` as delivered). A
   schema/policy mismatch is caught by `infra/test/identity-stack.test.ts` and
   the real-Cedar dev smoke, not at deploy-time validation.
7. **No MCP / agent integration.** `product-ordering` and `service-ordering`
   expose no MCP tools today; no agent calls these read APIs. Any future MCP
   tool calling these endpoints with a user's token inherits the same API rule
   (policy decision, fail closed, customer-scoped, no order data on refusal)
   because the tool goes through the API and cannot bypass the handler. Agents
   never read these tables directly.
8. **`containsAny` verification (TM-04)** — section 9: verified live against
   real Verified Permissions on 2026-12-30, **5/5 PASS**; the fallback was not
   invoked. The fallback (`_CONTAINS_ANY = False`, `.contains` permit
   condition, per-key loop, no `""` sentinel) preserves semantics and is
   recorded if a future engine ever rejects the operator.
9. **Spec-driven broad reads.** A user holding none of the scoped roles (for
   example `catalogManager`) and every registered M2M client keep full read
   access, including orders with no customer; the audience lists are the
   registered-system boundary. Audit history, writes, events and both UIs are
   unchanged. The spec-mandated 403-vs-404 distinction discloses existence for
   a known id (out-of-scope = 403, unknown = 404); the `productOrderId` filter
   refuses both unknowns and out-of-scope with an identical 403.
10. **Dev Portal fixture (`customer-a` project, 2026-12-30 state).** Dev has no
    `customer-a` umbrella or child orders (all 26 `umbrella` orders belong to
    `cust-1`; no `child` classification exists). The live `customer-a` project
    `5a7fbdca-69e5-42e4-9886-c93c107a30f6` has **26** milestone-linked order
    ids: **12** are in scope (carry `customer-a`) and read 200 for `galaxy-pm`;
    **14** are unknown to product-ordering or have no customer reference (0
    projection rows — the latest cloud-suite classification found 14 unknown
    with admin GET 404 and 0 out-of-scope/no-customer linked orders; the first
    live smoke run saw no-customer 403s). Both the smoke script and the
    cloud-gated dev suite classify each linked order from admin reads and
    assert the spec-correct status per order (`200` in scope; `403`
    no-customer/out-of-scope; `404` unknown); the fixed smoke script records
    the `customer-a` umbrella/child fixture counts as info and their absence
    never fails by itself. The umbrella/child/revision rule itself stays
    covered by the unit, contract and security fixtures (dedicated
    umbrella/child orders). The Portal customer precondition and the
    `relatedParty` PATCH limitation (item 1) stand.

## 13. Configuration

No new environment variable, SSM parameter, feature flag or secret is added in
any stack. Configuration used and unchanged:

| Setting | Where | Notes |
|---|---|---|
| `GALAXY_VP_POLICY_STORE_ID` | product-ordering **API** function; service-ordering API function | Existing. The product-ordering SQS consumer deliberately drops it (and `GALAXY_AUTH_AUDIENCE`, `GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`, `IDEMPOTENCY_TABLE_NAME`) — the queue path runs the shared accept module with no JWT/Cedar/idempotency step. |
| `verifiedpermissions:IsAuthorized` on `policyStoreArn` | product-ordering API role; service-ordering API role | Existing IAM, unchanged. |
| `GALAXY_DSQL_HOST`, `GALAXY_DSQL_REGION`, `GALAXY_DSQL_USER` | both ordering stacks' API functions (and the product-ordering consumer and migration function) | Existing: shared Foundation cluster, admin role; holds the order tables, `product_order_customer` and the shared identity directory/audit tables. |
| `GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`, `GALAXY_AUTH_AUDIENCE` | product-ordering API function; service-ordering API function | Existing, audiences unchanged (web client + the registered M2M clients already listed). |
| `GALAXY_POLICY_FORCE_FAIL` | test-only toggle | **Never** set by a stack (stack tests assert its absence in both ordering stacks) and not enabled in dev — the smoke locates both ordering API Lambdas via CloudFormation stack resources (tolerant of CDK 64-character name truncation) and asserts `GALAXY_POLICY_FORCE_FAIL` and `GALAXY_CEDAR_TARGET_ANY_MODE` are absent. It forces the policy-unavailable 503 path only for tests. |

No `GALAXY_CEDAR_TARGET_ANY_MODE` flag exists: the `containsAny` fallback is a
code constant in `order_scope.py`, not configuration. Secrets are unchanged and
are referenced by name only: the seeded demo users' passwords
(`galaxy/dev/identity/...`) and the service-ordering M2M client secret
(`galaxy/dev/service-ordering/m2m-client-secret`), read at run time by the
smoke script and never printed. This runbook contains no secrets and no real
customer data — only the demo customer keys (`customer-a`, `customer-b`, …).
