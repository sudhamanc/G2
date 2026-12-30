# Demo: scope-order-reads-to-assigned-customers — order reads scoped to assigned customers

**Change `scope-order-reads-to-assigned-customers`** (roadmap row 29). A
customer project manager (`galaxy-pm`, assigned to `customer-a` only) opens a
`customer-a` project in the Project Portal and its umbrella order and child
orders load as before. The same PM lists product orders and sees only
`customer-a`'s **60** orders (`X-Total-Count` 60, not 384); opening another
customer's order or an order with no customer reference by id returns 403
`Forbidden` with no order data and no count headers, and an unknown id is 404.
The service-order list shows **30** orders; a `productOrderId` filter naming
another customer's product order is 403. Order operations, an administrator and
a service-account caller still see all **384** product orders and **100**
service orders, including orders with no customer, and the audit history stays
restricted to its existing roles (PM 403, `orderOperations` 200). An optional
`PATCH relatedParty` step moves an order and its service orders to another
customer and flips the two project managers' access; the reset restores the
order's `relatedParty` and removes the temporary assignment.

~5 minutes of beats against the deployed dev environment, plus the setup below
done once beforehand. Every step names the API/UI action and its expected
observable result. Deep-dive and operations:
[`docs/runbooks/scope-order-reads-to-assigned-customers.md`](../runbooks/scope-order-reads-to-assigned-customers.md),
design
[`openspec/changes/scope-order-reads-to-assigned-customers/design.md`](../../openspec/changes/scope-order-reads-to-assigned-customers/design.md),
ADRs
[0049](../adr/0049-order-customer-scoping-projection-and-shared-read.md) and
[0050](../adr/0050-dedicated-cedar-actions-and-permits-for-order-reads.md).

## Setup (before the demo)

- The **operator release gate** has been run (deploy order Identity →
  ProductOrdering → ServiceOrdering; see
  [`docs/runbooks/deploy-dev.md`](../runbooks/deploy-dev.md) and the change's
  `factory/deploy-report.md`): `Galaxy-dev-Identity` carries the Cedar actions,
  resource types and five additive permits; `Galaxy-dev-ProductOrdering` has
  the handler code, migrations 0037–0040 and the backfill; `Galaxy-dev-ServiceOrdering`
  has the handler code. No new stack, seed script or repoint is needed.
- `infra/cdk-outputs.dev.json` present; valid AWS credentials
  (`aws sts get-caller-identity --profile aws-toolkit`), region `us-east-2`.
- Dev seed data (measured 2026-12-29; the smoke checks drift): **384** product
  orders (60 `customer-a`, 27 `cust-1`, 17 `customer-b`, 17 `party-acme`,
  263 with no customer) and **100** service orders (30 `customer-a`, 20
  `customer-b`, 10 `cust-1`, 40 from product orders with no customer);
  `product_order_customer` has 121 own-customer rows plus inherited revision
  rows.
- Demo users come from the seeds (passwords read from Secrets Manager at run
  time, never printed): `galaxy-admin`
  (`galaxy/dev/identity/admin-user-password`), `galaxy-pm`
  (`galaxy/dev/identity/pm-user-password`, `customerProjectManager`, assigned
  to `customer-a`), `ops-1` (`orderOperations`,
  `galaxy/dev/identity/fixture-ops-1-password`) and `pm-3`
  (`customerProjectManager`, no customer assignment initially,
  `galaxy/dev/identity/fixture-pm-3-password`; used only for the optional
  flip). The Project Portal address is the `PortalUrl` output of the
  web-hosting stack.

Shell setup (from the repo root):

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
sub_of() {
  python3 -c 'import base64,json,sys; p=sys.argv[1].split(".")[1]; p+="="*(-len(p)%4); print(json.loads(base64.urlsafe_b64decode(p))["sub"])' "$1"
}

ADMIN_TOKEN=$(sign_in galaxy-admin galaxy/dev/identity/admin-user-password)
PM_TOKEN=$(sign_in galaxy-pm galaxy/dev/identity/pm-user-password)
OPS_TOKEN=$(sign_in ops-1 galaxy/dev/identity/fixture-ops-1-password)
```

**Seed discovery (as admin; the ids are what `po-a`/`po-b`/`po-n` name in the
design):** pick one `customer-a` order, one `customer-b` order and one order
with no customer reference from the admin product-order read, and the service
orders of the first two:

```bash
eval "$(.venv/bin/python - "$ADMIN_TOKEN" "$PO_BASE" "$SO_BASE" <<'PY'
import json, sys, urllib.request
token, po_base, so_base = sys.argv[1], sys.argv[2], sys.argv[3]
def get(url):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    return json.load(urllib.request.urlopen(req))
def keys(order):
    out = set()
    for entry in order.get("relatedParty") or []:
        if isinstance(entry, dict) and entry.get("role") == "customer":
            party = entry.get("partyOrPartyRole")
            value = party.get("id") if isinstance(party, dict) else entry.get("id")
            if isinstance(value, str) and value:
                out.add(value)
    return out
orders = get(f"{po_base}/productOrder?limit=1000")
services = get(f"{so_base}/serviceOrder?limit=1000")
so_by_po = {}
for s in services:
    for rel in s.get("relatedEntity") or []:
        if rel.get("role") == "productOrder" and rel.get("id"):
            so_by_po.setdefault(rel["id"], s["id"])
patchable = {"acknowledged", "inProgress"}
def pick(customer=None, need_service=False, want_patchable=False):
    for o in orders:
        ks = keys(o)
        if customer == "":
            if ks:
                continue
        elif customer and customer not in ks:
            continue
        if need_service and o["id"] not in so_by_po:
            continue
        if want_patchable and o.get("state") not in patchable:
            continue
        return o["id"]
    return ""
po_a = pick("customer-a", need_service=True) or pick("customer-a")
po_b = pick("customer-b", need_service=True, want_patchable=True) or pick("customer-b", need_service=True) or pick("customer-b")
po_n = pick("")
so_a = so_by_po.get(po_a, "")
so_b = so_by_po.get(po_b, "")
print(f"PO_A={po_a}")
print(f"PO_B={po_b}")
print(f"PO_N={po_n}")
print(f"SO_A={so_a}")
print(f"SO_B={so_b}")
PY
)"
```

**Expected:** five non-empty ids; `PO_A` carries a `customer-a` customer
reference, `PO_B` a `customer-b` reference (preferring an `acknowledged` or
`inProgress` order that has a service order), `PO_N` none. `PO_B` is returned
in a patchable state for the optional flip; if it is not, pick another
`inProgress` customer-b order with `GET /productOrder?state=inProgress&limit=1000`
and its service order with `GET /serviceOrder?productOrderId=<id>` as admin.

> The authority decision for every read is Amazon Verified Permissions; the
> refusals below are real policy decisions in dev, not stubs. No UI code
> changed in this change.

## Beat 1 — `galaxy-pm` opens a customer-a project in the Project Portal (0:45)

Sign in at the hosted Project Portal as `galaxy-pm` (password
`galaxy/dev/identity/pm-user-password`). The portfolio lists only the
`customer-a` projects. Open one: `/projects/<project-id>`.

**Expected (UI):** the hierarchy panel (`hierarchy-panel`) and the umbrella
roll-up panel (`umbrella-panel`) render; `umbrella-order-{umbrellaId}` shows
the project's umbrella order and its child orders, with no `umbrella-error`.
The panel is unchanged; it reads `GET /productOrder/{id}` for the project's
umbrella and child orders.

CLI equivalent (the same reads the panel makes):

```bash
# galaxy-pm's project list (project-management read scoping, already delivered):
curl -s "$PM_BASE/customerProject?limit=100" -H "Authorization: Bearer $PM_TOKEN" \
  | jq -r '.[] | "\(.id) \(.customerExternalId)"' | head -5

# As admin: the customer-a umbrella and one of its child orders:
UMB=$(curl -s "$PO_BASE/productOrder?limit=1000" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r '.[] | select(.orderClassification == "umbrella") | select([.relatedParty[]? | select(.role=="customer") | (.partyOrPartyRole.id // .id)] | index("customer-a")) | .id' | head -1)
CHILD=$(curl -s "$PO_BASE/productOrder?limit=1000" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq -r --arg u "$UMB" '.[] | select(.orderClassification == "child") | select(.parentOrderReference.id == $u) | .id' | head -1)

# As galaxy-pm (the Portal's two reads):
curl -si "$PO_BASE/productOrder/$UMB" -H "Authorization: Bearer $PM_TOKEN" | head -1
curl -si "$PO_BASE/productOrder/$CHILD" -H "Authorization: Bearer $PM_TOKEN" | head -1
```

**Expected:** the project list shows only `customer-a` projects; both order
reads are `HTTP/2 200`. (The precondition — a project's umbrella and child
orders carry the project's customer — holds on the seed; see the accepted
limitation for the `relatedParty` PATCH on a project-linked order.)

## Beat 2 — `galaxy-pm` lists product orders: 60 of 384 (0:45)

```bash
# First page, limit 50 — headers only:
curl -s -D - -o /dev/null "$PO_BASE/productOrder?limit=50&offset=0" \
  -H "Authorization: Bearer $PM_TOKEN" | grep -i "^HTTP\|^x-total-count\|^x-result-count"
# Every returned item is customer-a:
curl -s "$PO_BASE/productOrder?limit=50&offset=0" -H "Authorization: Bearer $PM_TOKEN" \
  | jq '[.[] | [.relatedParty[]? | select(.role=="customer") | (.partyOrPartyRole.id // .id)] | unique] | unique'

# Second page: offset 50:
curl -s -D - -o /dev/null "$PO_BASE/productOrder?limit=50&offset=50" \
  -H "Authorization: Bearer $PM_TOKEN" | grep -i "^HTTP\|^x-total-count\|^x-result-count"

# A state filter narrows only the visible set (never 384):
curl -s -D - -o /dev/null "$PO_BASE/productOrder?state=inProgress&limit=50" \
  -H "Authorization: Bearer $PM_TOKEN" | grep -i "^HTTP\|^x-total-count\|^x-result-count"
```

**Expected:**

- Page 1: `HTTP/2 200`, `x-total-count: 60`, `x-result-count: 50`; the jq
  output is `[["customer-a"]]` — every item belongs to `customer-a` only.
- Page 2 (`offset=50`): `x-total-count: 60`, `x-result-count: 10` (10 orders
  left in the visible set).
- State filter: `HTTP/2 200`, and `x-total-count` is the number of
  `customer-a` orders in that state (at most 60, every item still
  `customer-a`); as admin the same filter total is never smaller. Before this
  change the same call returned all 384 orders for `galaxy-pm`.

## Beat 3 — opening another customer's order, a no-customer order and an unknown id (0:45)

```bash
# Assigned order -> 200:
curl -si "$PO_BASE/productOrder/$PO_A" -H "Authorization: Bearer $PM_TOKEN" | head -1

# Another customer's order -> 403 TMF Error, no order data, no counts:
curl -s "$PO_BASE/productOrder/$PO_B" -H "Authorization: Bearer $PM_TOKEN" | jq .
curl -s -D - -o /dev/null "$PO_BASE/productOrder/$PO_B" \
  -H "Authorization: Bearer $PM_TOKEN" | grep -i "^x-total-count\|^x-result-count"   # prints nothing

# Order with no customer reference -> 403, same refusal:
curl -s "$PO_BASE/productOrder/$PO_N" -H "Authorization: Bearer $PM_TOKEN" | jq .

# Unknown id -> 404 NotFound (a malformed path id is also 404):
curl -si "$PO_BASE/productOrder/00000000-0000-4000-8000-000000000000" \
  -H "Authorization: Bearer $PM_TOKEN" | head -1
```

**Expected:** `PO_A` is `HTTP/2 200`; `PO_B` and `PO_N` both answer `403` with
the body `{"code":"403","reason":"Forbidden","status":"403"}` — only TMF
`Error` keys, no order fields, items, customer references or external id — and
no `X-Total-Count` / `X-Result-Count` headers (the response echoes
`X-Correlation-Id`, and one `identity_audit_entry` row `request.denied` /
`denied` exists for the correlation id, target `ProductOrder:<id>`). The
unknown id is `HTTP/2 404`.

## Beat 4 — service orders follow their product order's customer (0:45)

```bash
# galaxy-pm's service-order list:
curl -s -D - -o /dev/null "$SO_BASE/serviceOrder?limit=50" \
  -H "Authorization: Bearer $PM_TOKEN" | grep -i "^HTTP\|^x-total-count\|^x-result-count"

# Assigned service order -> 200; another customer's -> 403:
curl -si "$SO_BASE/serviceOrder/$SO_A" -H "Authorization: Bearer $PM_TOKEN" | head -1
curl -si "$SO_BASE/serviceOrder/$SO_B" -H "Authorization: Bearer $PM_TOKEN" | head -1

# productOrderId filter naming another customer's product order -> 403,
# identical for an unknown product order id (no orders, no count):
curl -s "$SO_BASE/serviceOrder?productOrderId=$PO_B" -H "Authorization: Bearer $PM_TOKEN" | jq .
curl -s "$SO_BASE/serviceOrder?productOrderId=00000000-0000-4000-8000-000000000000" \
  -H "Authorization: Bearer $PM_TOKEN" | jq .

# Decomposition status follows the product order's customer:
curl -si "$SO_BASE/decomposition/$PO_A" -H "Authorization: Bearer $PM_TOKEN" | head -1
curl -si "$SO_BASE/decomposition/$PO_B" -H "Authorization: Bearer $PM_TOKEN" | head -1
```

**Expected:** the service-order list is `HTTP/2 200` with `x-total-count: 30`
and `x-result-count: 30` (all from `customer-a` product orders); `SO_A` is
`200`, `SO_B` is `403` with the same TMF `Error` body as Beat 3; both
`productOrderId` filter calls answer the **identical** `403` body
`{"code":"403","reason":"Forbidden","status":"403"}` with no orders and no
count headers (the unknown product order does not disclose its non-existence);
`GET /decomposition/{productOrderId}` is `200` for `PO_A` (it has service
orders, so a decomposition run exists) and `403` for `PO_B`. The service
order's own `relatedParty` snapshot does not decide scope — the product order's
current customer references do.

## Beat 5 — admin, orderOperations and a machine caller still see all 384 / 100 (0:45)

```bash
for TOK in "$ADMIN_TOKEN" "$OPS_TOKEN"; do
  curl -s -D - -o /dev/null "$PO_BASE/productOrder?limit=50" \
    -H "Authorization: Bearer $TOK" | grep -i "^HTTP\|^x-total-count"
  curl -s -D - -o /dev/null "$SO_BASE/serviceOrder?limit=50" \
    -H "Authorization: Bearer $TOK" | grep -i "^HTTP\|^x-total-count"
done

# An order with no customer reference is visible to unrestricted callers:
curl -si "$PO_BASE/productOrder/$PO_N" -H "Authorization: Bearer $OPS_TOKEN" | head -1
```

**Expected:** each call is `HTTP/2 200` with `x-total-count: 384` for product
orders and `x-total-count: 100` for service orders, for both `galaxy-admin` and
`ops-1`; `PO_N` is `HTTP/2 200` for `ops-1` (it was 403 for `galaxy-pm`).

Machine caller (the service-ordering M2M client; read the secret at run time,
never print it):

```bash
M2M_CLIENT_ID=$(python3 -c "import json;print(json.loads(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ComponentIdentities']['PublisherClientIds'])['service-ordering'])")
M2M_SECRET=$(aws secretsmanager get-secret-value --secret-id galaxy/dev/service-ordering/m2m-client-secret \
  --query SecretString --output text --profile aws-toolkit --region us-east-2)
TOKEN_ENDPOINT=$(python3 -c "import json;d=json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Identity']['UserPoolDomain'];print((d.rstrip('/') if d.startswith('http') else f'https://{d}.auth.us-east-2.amazoncognito.com')+'/oauth2/token')")
M2M_TOKEN=$(curl -s -X POST "$TOKEN_ENDPOINT" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  --data-urlencode "grant_type=client_credentials" \
  --data-urlencode "client_id=$M2M_CLIENT_ID" \
  --data-urlencode "client_secret=$M2M_SECRET" | jq -r .access_token)
curl -s -D - -o /dev/null "$PO_BASE/productOrder?limit=50" \
  -H "Authorization: Bearer $M2M_TOKEN" | grep -i "^HTTP\|^x-total-count"
curl -s -D - -o /dev/null "$SO_BASE/serviceOrder?limit=50" \
  -H "Authorization: Bearer $M2M_TOKEN" | grep -i "^HTTP\|^x-total-count"
```

**Expected:** `200` with `x-total-count: 384` and `x-total-count: 100`. The
same legs are part of `scripts/smoke_scope_order_reads.py` (a token can be
passed with `--m2m-token`).

## Beat 6 — audit history stays restricted to its existing roles (0:30)

```bash
# The project manager (holding only customerProjectManager) is refused, even when assigned:
curl -s "$PO_BASE/auditRecord?limit=5" -H "Authorization: Bearer $PM_TOKEN" | jq .

# orderOperations keeps its audit-history read:
curl -si "$PO_BASE/auditRecord?limit=5" -H "Authorization: Bearer $OPS_TOKEN" | head -1
```

**Expected:** `galaxy-pm` gets `403` with
`{"code":"403","reason":"Forbidden","status":"403"}` (the existing
`viewProductOrderData` decision on `ProductOrderAudit`; unchanged by this
change — a caller holding only `customerProjectManager` is refused); `ops-1`
gets `HTTP/2 200` with audit records.

## Beat 7 (optional) — `PATCH relatedParty` moves an order and its service orders; two PMs flip (0:50)

Use a `customer-b`-only viewer for the flip: give the fixture user `pm-3`
(initially no customer assignment) a temporary `customer-b` assignment with the
admin API — assignments take effect on the very next request with no redeploy.

```bash
PM3_TOKEN=$(sign_in pm-3 galaxy/dev/identity/fixture-pm-3-password)
PM3_SUB=$(sub_of "$PM3_TOKEN")
curl -s -X POST "$ID_BASE/customerAssignment" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-$(uuidgen)" \
  -d '{"user": {"id": "'"$PM3_SUB"'"}, "customer": {"id": "customer-b"}}' \
  | jq '{id, customer: .customer.id}'

# Before the move: pm-3 (customer-b) sees the order and its service order; galaxy-pm (customer-a) does not:
curl -si "$PO_BASE/productOrder/$PO_B" -H "Authorization: Bearer $PM3_TOKEN" | head -1
curl -si "$SO_BASE/serviceOrder/$SO_B" -H "Authorization: Bearer $PM3_TOKEN" | head -1
curl -si "$PO_BASE/productOrder/$PO_B" -H "Authorization: Bearer $PM_TOKEN" | head -1
curl -si "$SO_BASE/serviceOrder/$SO_B" -H "Authorization: Bearer $PM_TOKEN" | head -1
```

**Expected:** `200`, `200` for `pm-3`; `403`, `403` for `galaxy-pm`.

Move the order's customer reference to `customer-a` (arrays are replaced
wholesale; the order must be `acknowledged` or `inProgress`, else `409
StateConflict`):

```bash
ORIG_RP=$(curl -s "$PO_BASE/productOrder/$PO_B" -H "Authorization: Bearer $ADMIN_TOKEN" | jq -c '.relatedParty')
curl -s -X PATCH "$PO_BASE/productOrder/$PO_B" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" -H "Idempotency-Key: demo-$(uuidgen)" \
  -d '{"relatedParty":[{"role":"customer","partyOrPartyRole":{"@type":"PartyRef","id":"customer-a","name":"Customer A"}}]}' \
  | jq '{id, state}'

# After the move: galaxy-pm sees the order and its service order; pm-3 does not:
curl -si "$PO_BASE/productOrder/$PO_B" -H "Authorization: Bearer $PM_TOKEN" | head -1
curl -si "$SO_BASE/serviceOrder/$SO_B" -H "Authorization: Bearer $PM_TOKEN" | head -1
curl -si "$PO_BASE/productOrder/$PO_B" -H "Authorization: Bearer $PM3_TOKEN" | head -1
curl -si "$SO_BASE/serviceOrder/$SO_B" -H "Authorization: Bearer $PM3_TOKEN" | head -1
curl -s -D - -o /dev/null "$PO_BASE/productOrder?limit=50" -H "Authorization: Bearer $PM_TOKEN" | grep -i "^x-total-count"
curl -s -D - -o /dev/null "$SO_BASE/serviceOrder?limit=50" -H "Authorization: Bearer $PM_TOKEN" | grep -i "^x-total-count"
```

**Expected:** the PATCH returns `200` with the order's id and unchanged state
(no event is published — only a date change publishes
`ProductOrderAttributeValueChangeEvent`); `galaxy-pm` now gets `200` on both
the product order and its service order and the product list total reads `61`
and the service list total `31` while the order is moved; `pm-3` now gets `403`
on both. The service order moved with the product order because scope is
resolved from the product order's current customer references at read time (a
`PATCH /serviceOrder/{id}` of `relatedParty` alone would not move scope).

**Reset (restore the order's `relatedParty` and remove the temporary
assignment):**

```bash
curl -s -X PATCH "$PO_BASE/productOrder/$PO_B" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" -H "Idempotency-Key: demo-$(uuidgen)" \
  -d "{\"relatedParty\": $ORIG_RP}" | jq '{id, state}'

# Verify: pm-3 200 again, galaxy-pm 403 again, totals back to 60 / 30:
curl -si "$PO_BASE/productOrder/$PO_B" -H "Authorization: Bearer $PM3_TOKEN" | head -1
curl -si "$PO_BASE/productOrder/$PO_B" -H "Authorization: Bearer $PM_TOKEN" | head -1
curl -s -D - -o /dev/null "$PO_BASE/productOrder?limit=50" -H "Authorization: Bearer $PM_TOKEN" | grep -i "^x-total-count"
curl -s -D - -o /dev/null "$SO_BASE/serviceOrder?limit=50" -H "Authorization: Bearer $PM_TOKEN" | grep -i "^x-total-count"

# Remove the temporary pm-3 customer-b assignment (204):
PM3_ASSIGNMENT=$(curl -s "$ID_BASE/customerAssignment?user=$PM3_SUB" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq -r '.[0].id')
curl -si -X DELETE "$ID_BASE/customerAssignment/$PM3_ASSIGNMENT" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Idempotency-Key: demo-$(uuidgen)" | head -1
```

**Expected:** the restore PATCH is `200`; `pm-3` reads the order `200` again,
`galaxy-pm` is `403` again, and the totals are `60` (product) and `30`
(service); the assignment delete is `HTTP/2 204`. Re-running the beats starts
from the original seed state.

## Gate and error reasons in this demo

| Reason | Status | Where it appears in the beats |
|---|---|---|
| `Forbidden` | 403 | Beat 3 (other customer, no customer), Beat 4 (service order, `productOrderId` filter, decomposition), Beat 6 (PM audit history), Beat 7 (before/after the flip) |
| `NotFound` | 404 | Beat 3 (unknown order id) |
| `InvalidInput` | 400 | Not shown: malformed `productOrderId` on `GET /decomposition/{productOrderId}` or `GET /serviceOrder?productOrderId=` (e.g. `not-a-uuid`); validation runs before any policy call |
| `PolicyServiceUnavailable` | 503 | Not enabled in dev (`GALAXY_POLICY_FORCE_FAIL` is a test-only toggle, absent on dev); proven in tests and the runbook's troubleshooting section |
| `ServiceUnavailable` | 503 | Not shown: order-store DSQL failure; distinct from `PolicyServiceUnavailable` |
| `StateConflict` | 409 | Beat 7 only if the flipped order is not `acknowledged`/`inProgress` |

**Refusals never leak data:** every 403/503 body has only TMF `Error` keys
(`code`, `reason`, optional `message`/`status`/`referenceError`/`@type`), no
order fields, items, `relatedParty`, customer keys, external ids or counts, no
`X-Total-Count`/`X-Result-Count` header, and an echoed `X-Correlation-Id` with a
matching `identity_audit_entry` row (`request.denied` / `request.unavailable`,
target `resource[:id]`). Success reads write no audit row.

## Talking points

- **TMF standards:** the eight reads are the TMF622/TMF641 operations
  (`GET /productOrder`, `/productOrder/{id}`, item relationships, cancel
  product order; `GET /serviceOrder`, `/serviceOrder/{id}`, cancel service
  order, decomposition status) with TMF630 conventions: `id`/`href`/`@type`,
  `offset`/`limit` with `X-Total-Count`/`X-Result-Count` (now scoped), `fields=`
  attribute selection, `application/merge-patch+json` for PATCH, the TMF
  `Error` schema with `code`/`reason`. Contracts
  `product-ordering.yaml` **1.5.0** and `service-ordering.yaml` **1.1.0** add
  `403` and `503` to the eight read operations; no field, path, parameter or
  event changed. Roles are TMF672-shaped groups (`customerProjectManager`,
  `programManager`, `admin`, `orderOperations`, `integrationEngineer`,
  `internalReadOnly`).
- **Policy as code, assignments as data:** the rule is two Cedar actions
  (`readProductOrderData`, `readServiceOrderData`), three new resource types
  (`ProductOrderCollection`, `ServiceOrderCollection`,
  `ServiceOrderDecomposition`) and five additive permits in
  `infra/lib/identity-stack.ts` (unrestricted, scoped collections, scoped
  product-order record, scoped service-order record, client). Assignments and
  supervision are DSQL data read at decision time — granting, revoking or
  changing a role (fresh token) takes effect on the next request with no
  redeploy. The audit-history decision (`viewProductOrderData` on
  `ProductOrderAudit`) is untouched.
- **Catalog-driven orchestration is untouched:** this change is read
  authorization and scoping only. Decomposition, plans, plan items, the
  coordinator, jeopardy/fallout, commands (accept, PATCH, hold/unhold,
  cancellation, item relationships, decomposition trigger) and their Cedar
  decisions are unchanged. No new endpoint, field, role, table, queue, secret
  or env var.
- **Sync and async on the read edge:** every read is synchronous REST with a
  fail-closed policy decision (gate before any load, record decision with the
  parent order's effective customer keys; 1 decision per collection, 2 per
  single/sub-resource). The only async touch point is the existing intake SQS
  consumer: the shared accept module writes `product_order_customer` in the
  same DSQL transaction as the order (sync and async accept alike), so there is
  no staleness window and no new event, outbox row, queue or DLQ. Refusals and
  policy unavailability are audited in `identity_audit_entry`; correlation ids
  flow end to end.
- **Security by construction:** fail closed twice (401 authentication, then
  403 deny / 503 policy unavailable); the gate decision runs before any order
  load, so an unauthorized caller cannot probe existence; out-of-scope and
  no-customer orders return 403 while unknown ids return 404; the
  `productOrderId` filter refuses unknown and out-of-scope identically so
  existence is not disclosed; refusal bodies carry no order data and no counts;
  the every-read SQL predicate is parameterized (`customer_key = ANY(%s)`),
  index-backed (`product_order_customer_customer_idx`), and shared by the count
  and the page so totals are exact; `service-ordering` reads the projection
  read-only and never `product_order` or `order_payload` (ADR-0049).
- **Accepted limitations to call out:** no customer search filter, Studio
  Orders/Umbrella pages or order contents (roadmap rows 30–31); no event for a
  scope change; a `relatedParty` PATCH on a project-linked order leaves the
  project with the original customer while the original PM receives 403 from
  the Portal read; the static backfill covers 4 revision hops (the runtime
  PATCH recopies the full graph); the policy store validation stays `OFF`; no
  UI, write-path, MCP or agent change.
- **AI agents and live onboarding:** no MCP tools exist for these order reads,
  so no agent or model profile changes; any future tool calling these endpoints
  with a user's token inherits the handler rule (the tool cannot bypass the
  decision). No outbound call, connector, mapping or simulator changes — the
  integration hub is untouched; SSRF surface unchanged.
