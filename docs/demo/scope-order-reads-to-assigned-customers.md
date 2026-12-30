# Demo: scope-order-reads-to-assigned-customers — order reads scoped to assigned customers

**Change `scope-order-reads-to-assigned-customers`** (roadmap row 29). A
customer project manager (`galaxy-pm`, assigned to `customer-a` only) opens a
`customer-a` project in the Project Portal and its project-linked orders follow
the scope rule. The same PM lists product orders and sees only the `customer-a`
subset of the live order book — **64 of 395** on 2026-12-30: `X-Total-Count`
is the live `customer-a` count, not the whole book (the 2026-12-29 validated
baseline snapshot was 60 of 384; dev drifted as release smokes added orders).
Opening another customer's order or an order with no customer reference by id
returns 403 `Forbidden` with no order data and no count headers, and an unknown
id is 404. The service-order list shows the service orders whose originating
product order currently carries `customer-a` (**10** on 2026-12-30; 30 at the
baseline); a `productOrderId` filter naming another customer's product order
is 403. Order operations, an administrator and a service-account caller still
see the whole book — **395** product orders and **185** service orders on
2026-12-30 (**384** / **100** at the baseline), including orders with no
customer — and the audit history stays restricted to its existing roles (PM
403, `orderOperations` 200). An optional `PATCH relatedParty` step moves a
`customer-a` order and its service order to `customer-b` and flips the two
project managers' access; the reset restores the order's `relatedParty` and
removes the temporary assignment.

Every count in this note is the 2026-12-30 measured dev state; dev drifts as
release smokes add orders, so read `X-Total-Count` from the response (the
queries below derive the expected total from the live responses) rather than
expecting a fixed number — the smoke script and the cloud-gated dev suite
derive every expected count at run time from live admin reads and the
projection.

~5 minutes of beats against the deployed dev environment, plus the setup below
done once beforehand. Every step names the API/UI action and its expected
observable result. Deep-dive and operations:
[`docs/runbooks/scope-order-reads-to-assigned-customers.md`](../runbooks/scope-order-reads-to-assigned-customers.md),
design
[`openspec/changes/archive/2026-12-30-scope-order-reads-to-assigned-customers/design.md`](../../openspec/changes/archive/2026-12-30-scope-order-reads-to-assigned-customers/design.md),
ADRs
[0049](../adr/0049-order-customer-scoping-projection-and-shared-read.md) and
[0050](../adr/0050-dedicated-cedar-actions-and-permits-for-order-reads.md).

## Setup (before the demo)

- The **operator release gate** has been run — the release applied 2026-12-30
  (exit 0, deploy order Identity → ProductOrdering → ServiceOrdering) and the
  first live smoke run recorded findings D1–D4, now fixed; the final live smoke
  passed 37 of 37 checks. See
  [`docs/runbooks/deploy-dev.md`](../runbooks/deploy-dev.md) and the change's
  `factory/deploy-report.md`. `Galaxy-dev-Identity` carries the Cedar actions,
  resource types and five additive permits; `Galaxy-dev-ProductOrdering` has
  the handler code, migrations 0037–0040 and the backfill; `Galaxy-dev-ServiceOrdering`
  has the handler code. No new stack, seed script or repoint is needed.
- `infra/cdk-outputs.dev.json` present; valid AWS credentials
  (`aws sts get-caller-identity --profile aws-toolkit`), region `us-east-2`.
- Dev data — snapshot and drift. The validated **2026-12-29 baseline
  snapshot** was **384** product orders (60 `customer-a`, 27 `cust-1`, 17
  `customer-b`, 17 `party-acme`, 263 none), **100** service orders (30
  `customer-a`, 20 `customer-b`, 10 `cust-1`, 40 from no-customer product
  orders) and `product_order_customer` 121 own rows plus inherited revision
  rows. Dev drifts as release smokes add orders; the **2026-12-30 measured
  state** is **395** product orders (64 `customer-a`, 34 `cust-1`, 17
  `customer-b`, 17 `party-acme`, 263 none), **185** service orders (163 from
  no-customer product orders, 10 from `customer-a` product orders, 12 from
  `party-acme` product orders — no `customer-b` or `cust-1` service orders
  today) and `product_order_customer` **132 own / 0 inherited** (all 28
  revisions are revisions of no-customer orders). Every beat below quotes the
  live `X-Total-Count` and the current measured values in parentheses; the
  smoke and cloud-gated tests derive expected values the same way (no
  hard-coded 384/60/30/100/121).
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
design):** pick a `customer-a` order with a service order (`PO_A`/`SO_A`), an
out-of-scope `customer-b` order (`PO_B`), a no-customer order (`PO_N`) and a
non-customer-a order with a service order (`PO_X`/`SO_X`):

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
def pick(customer=None, need_service=False, want_patchable=False, not_customer=None):
    for o in orders:
        ks = keys(o)
        if customer == "":
            if ks:
                continue
        elif customer and customer not in ks:
            continue
        if not_customer and not_customer in ks:
            continue
        if need_service and o["id"] not in so_by_po:
            continue
        if want_patchable and o.get("state") not in patchable:
            continue
        return o["id"]
    return ""
po_a = pick("customer-a", need_service=True, want_patchable=True) or pick("customer-a", need_service=True) or pick("customer-a")
po_b = pick("customer-b") or pick("customer-b", need_service=True)
po_n = pick("")
po_x = pick(not_customer="customer-a", need_service=True)
so_a = so_by_po.get(po_a, "")
so_x = so_by_po.get(po_x, "")
print(f"PO_A={po_a}")
print(f"SO_A={so_a}")
print(f"PO_B={po_b}")
print(f"PO_N={po_n}")
print(f"PO_X={po_x}")
print(f"SO_X={so_x}")
PY
)"
```

**Expected:** six non-empty ids. `PO_A` carries a `customer-a` customer
reference and has a service order (`SO_A`), preferring an `acknowledged` or
`inProgress` order for the optional flip; `PO_B` is a `customer-b` order (out
of scope for `galaxy-pm`); `PO_N` has no customer reference; `PO_X` is a
non-customer-a order with a service order (`SO_X`, e.g. a `party-acme` or
no-customer order) used for the out-of-scope service-order, `productOrderId`
filter and decomposition 403 checks — on 2026-12-30 no service order links to a
`customer-b` product order. If `PO_A` is not in a patchable state, pick another
`acknowledged`/`inProgress` `customer-a` order with a service order via
`GET /productOrder?state=inProgress&limit=1000` and
`GET /serviceOrder?productOrderId=<id>` as admin.

> The authority decision for every read is Amazon Verified Permissions; the
> refusals below are real policy decisions in dev, not stubs. No UI code
> changed in this change.

## Beat 1 — `galaxy-pm` opens a customer-a project in the Project Portal (0:45)

Sign in at the hosted Project Portal as `galaxy-pm` (password
`galaxy/dev/identity/pm-user-password`). The portfolio lists only the
`customer-a` projects. Open the customer-a project that has milestone-linked
orders (`5a7fbdca-69e5-42e4-9886-c93c107a30f6` on 2026-12-30):
`/projects/<project-id>`.

**Expected (UI):** the hierarchy panel (`hierarchy-panel`) renders; the panel
is unchanged and reads `GET /productOrder/{id}` for the project's
milestone-linked orders. On current dev the project has **no customer-a
umbrella/child pair** — all 26 `umbrella` orders belong to `cust-1` and no
order has `orderClassification: child` — and 14 of its 26 milestone-linked
order ids are unknown or have no customer reference, so the umbrella roll-up
surfaces its existing error state (`umbrella-error`) rather than a roll-up. If
every linked order carries the project's customer (the documented
precondition), the panel renders `umbrella-order-{id}` rows with no error.

CLI equivalent (the same reads the panel makes):

```bash
# galaxy-pm's project list (project-management read scoping, already delivered):
curl -s "$PM_BASE/customerProject?limit=100" -H "Authorization: Bearer $PM_TOKEN" \
  | jq -r '.[] | "\(.id) \(.customerExternalId)"' | head -5

# The customer-a project with milestone-linked orders (this id on 2026-12-30):
PROJ=5a7fbdca-69e5-42e4-9886-c93c107a30f6
curl -s "$PM_BASE/milestone?customerProjectId=$PROJ&limit=100" \
  -H "Authorization: Bearer $PM_TOKEN" \
  | jq -r '[.[].orderId] | unique[]' \
  | while read -r ID; do
      curl -s -o /dev/null -w "%{http_code}\n" "$PO_BASE/productOrder/$ID" \
        -H "Authorization: Bearer $PM_TOKEN"
    done | sort | uniq -c
```

**Expected:** the project list shows only `customer-a` projects; the linked
orders are **26** on 2026-12-30 and reading them as `galaxy-pm` yields
**12 `200`** (orders carrying `customer-a`, in scope) and **14 `404`** (unknown
to product-ordering) — a present order with no customer reference or another
customer's order would answer `403` TMF `Error`. The latest cloud-suite
classification found 14 unknown (admin GET 404) and 0 out-of-scope/no-customer
linked orders; the first live smoke run saw 14 no-customer `403`s. Product
behavior is spec-correct; the umbrella/child/revision rule itself is covered by
the unit, contract and security fixtures (dedicated umbrella/child orders). See
the accepted limitation for a `relatedParty` PATCH on a project-linked order.

## Beat 2 — `galaxy-pm` lists product orders: the customer-a subset of the live book (0:45)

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

# A state filter narrows only the visible set (never the whole book):
curl -s -D - -o /dev/null "$PO_BASE/productOrder?state=inProgress&limit=50" \
  -H "Authorization: Bearer $PM_TOKEN" | grep -i "^HTTP\|^x-total-count\|^x-result-count"
```

**Expected:**

- Page 1: `HTTP/2 200`, `x-total-count` = the live `customer-a` order count
  (**64** on 2026-12-30; 60 at the 2026-12-29 baseline), `x-result-count: 50`;
  the jq output is `[["customer-a"]]` — every item belongs to `customer-a`
  only.
- Page 2 (`offset=50`): `x-total-count` the same live total (**64**),
  `x-result-count` the remainder (**14** on 2026-12-30; 10 at the baseline).
- State filter: `HTTP/2 200`, and `x-total-count` is the number of `customer-a`
  orders in that state (measured 2026-12-30: `state=inProgress` = **3**; at
  most the live `customer-a` total, every item still `customer-a`); as admin
  the same filter total is never smaller. Before this change the same call
  returned the whole book for `galaxy-pm` (395 today; 384 at the baseline).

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

# Assigned service order -> 200; an out-of-scope service order -> 403:
curl -si "$SO_BASE/serviceOrder/$SO_A" -H "Authorization: Bearer $PM_TOKEN" | head -1
curl -si "$SO_BASE/serviceOrder/$SO_X" -H "Authorization: Bearer $PM_TOKEN" | head -1

# productOrderId filter naming another customer's product order -> 403,
# identical for an unknown product order id (no orders, no count):
curl -s "$SO_BASE/serviceOrder?productOrderId=$PO_B" -H "Authorization: Bearer $PM_TOKEN" | jq .
curl -s "$SO_BASE/serviceOrder?productOrderId=00000000-0000-4000-8000-000000000000" \
  -H "Authorization: Bearer $PM_TOKEN" | jq .

# Decomposition status follows the product order's customer:
curl -si "$SO_BASE/decomposition/$PO_A" -H "Authorization: Bearer $PM_TOKEN" | head -1
curl -si "$SO_BASE/decomposition/$PO_X" -H "Authorization: Bearer $PM_TOKEN" | head -1
```

**Expected:** the service-order list is `HTTP/2 200` with `x-total-count` and
`x-result-count` equal to the live count of service orders whose originating
product order currently carries `customer-a` (**10** on 2026-12-30; 30 at the
2026-12-29 baseline); `SO_A` is `200`, `SO_X` is `403` with the same TMF
`Error` body as Beat 3; both `productOrderId` filter calls answer the
**identical** `403` body `{"code":"403","reason":"Forbidden","status":"403"}`
with no orders and no count headers (the unknown product order does not
disclose its non-existence); `GET /decomposition/{productOrderId}` is `200` for
`PO_A` (it has a service order, so a decomposition run exists) and `403` for
`PO_X` (a non-customer-a order with a decomposition run; an order with no run
is `404`). The service order's own `relatedParty` snapshot does not decide
scope — the product order's current customer references do.

## Beat 5 — admin, orderOperations and a machine caller still see the whole book (0:45)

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

**Expected:** each call is `HTTP/2 200` with `x-total-count` equal to the live
all-order totals — **395** product orders and **185** service orders on
2026-12-30 (**384** / **100** at the 2026-12-29 baseline; totals drift as
release smokes add orders) — for both `galaxy-admin` and `ops-1`; `PO_N` is
`HTTP/2 200` for `ops-1` (it was 403 for `galaxy-pm`).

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

**Expected:** `200` with the same live all-order totals (`x-total-count` 395
product / 185 service on 2026-12-30; 384 / 100 at the 2026-12-29 baseline).
The same legs are part of `scripts/smoke_scope_order_reads.py` (a token can be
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

## Beat 7 (optional) — `PATCH relatedParty` moves an order and its service order; two PMs flip (0:50)

Use a `customer-b`-only viewer for the flip: give the fixture user `pm-3`
(initially no customer assignment) a temporary `customer-b` assignment with the
admin API — assignments take effect on the very next request with no redeploy.
The flip target is `PO_A` (a `customer-a` order with a service order `SO_A`,
in `acknowledged`/`inProgress`): on 2026-12-30 there are no `customer-b` service
orders, so a `customer-a` order with a service order is the pair that
demonstrates the service order moving with its product order.

```bash
PM3_TOKEN=$(sign_in pm-3 galaxy/dev/identity/fixture-pm-3-password)
PM3_SUB=$(sub_of "$PM3_TOKEN")
curl -s -X POST "$ID_BASE/customerAssignment" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-$(uuidgen)" \
  -d '{"user": {"id": "'"$PM3_SUB"'"}, "customer": {"id": "customer-b"}}' \
  | jq '{id, customer: .customer.id}'

# Before the move: galaxy-pm (customer-a) sees the order and its service order; pm-3 (customer-b) does not:
curl -si "$PO_BASE/productOrder/$PO_A" -H "Authorization: Bearer $PM_TOKEN" | head -1
curl -si "$SO_BASE/serviceOrder/$SO_A" -H "Authorization: Bearer $PM_TOKEN" | head -1
curl -si "$PO_BASE/productOrder/$PO_A" -H "Authorization: Bearer $PM3_TOKEN" | head -1
curl -si "$SO_BASE/serviceOrder/$SO_A" -H "Authorization: Bearer $PM3_TOKEN" | head -1
```

**Expected:** `200`, `200` for `galaxy-pm`; `403`, `403` for `pm-3`.

Move the order's customer reference to `customer-b` (arrays are replaced
wholesale; the order must be `acknowledged` or `inProgress`, else `409
StateConflict`):

```bash
ORIG_RP=$(curl -s "$PO_BASE/productOrder/$PO_A" -H "Authorization: Bearer $ADMIN_TOKEN" | jq -c '.relatedParty')
curl -s -X PATCH "$PO_BASE/productOrder/$PO_A" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" -H "Idempotency-Key: demo-$(uuidgen)" \
  -d '{"relatedParty":[{"role":"customer","partyOrPartyRole":{"@type":"PartyRef","id":"customer-b","name":"Customer B"}}]}' \
  | jq '{id, state}'

# After the move: pm-3 sees the order and its service order; galaxy-pm does not:
curl -si "$PO_BASE/productOrder/$PO_A" -H "Authorization: Bearer $PM_TOKEN" | head -1
curl -si "$SO_BASE/serviceOrder/$SO_A" -H "Authorization: Bearer $PM_TOKEN" | head -1
curl -si "$PO_BASE/productOrder/$PO_A" -H "Authorization: Bearer $PM3_TOKEN" | head -1
curl -si "$SO_BASE/serviceOrder/$SO_A" -H "Authorization: Bearer $PM3_TOKEN" | head -1
curl -s -D - -o /dev/null "$PO_BASE/productOrder?limit=50" -H "Authorization: Bearer $PM_TOKEN" | grep -i "^x-total-count"
curl -s -D - -o /dev/null "$SO_BASE/serviceOrder?limit=50" -H "Authorization: Bearer $PM_TOKEN" | grep -i "^x-total-count"
```

**Expected:** the PATCH returns `200` with the order's id and unchanged state
(no event is published — only a date change publishes
`ProductOrderAttributeValueChangeEvent`); `pm-3` now gets `200` on both the
product order and its service order; `galaxy-pm` now gets `403` on both, and
its list totals drop by one from the live `customer-a` subset (**63** product /
**9** service on 2026-12-30; 59 / 29 at the 2026-12-29 baseline). The service
order moved with the product order because scope is resolved from the product
order's current customer references at read time (a `PATCH /serviceOrder/{id}`
of `relatedParty` alone would not move scope).

**Reset (restore the order's `relatedParty` and remove the temporary
assignment):**

```bash
curl -s -X PATCH "$PO_BASE/productOrder/$PO_A" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" -H "Idempotency-Key: demo-$(uuidgen)" \
  -d "{\"relatedParty\": $ORIG_RP}" | jq '{id, state}'

# Verify: galaxy-pm 200 again, pm-3 403 again, totals back to the live customer-a subset:
curl -si "$PO_BASE/productOrder/$PO_A" -H "Authorization: Bearer $PM_TOKEN" | head -1
curl -si "$SO_BASE/serviceOrder/$SO_A" -H "Authorization: Bearer $PM_TOKEN" | head -1
curl -si "$PO_BASE/productOrder/$PO_A" -H "Authorization: Bearer $PM3_TOKEN" | head -1
curl -s -D - -o /dev/null "$PO_BASE/productOrder?limit=50" -H "Authorization: Bearer $PM_TOKEN" | grep -i "^x-total-count"
curl -s -D - -o /dev/null "$SO_BASE/serviceOrder?limit=50" -H "Authorization: Bearer $PM_TOKEN" | grep -i "^x-total-count"

# Remove the temporary pm-3 customer-b assignment (204):
PM3_ASSIGNMENT=$(curl -s "$ID_BASE/customerAssignment?user=$PM3_SUB" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq -r '.[0].id')
curl -si -X DELETE "$ID_BASE/customerAssignment/$PM3_ASSIGNMENT" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Idempotency-Key: demo-$(uuidgen)" | head -1
```

**Expected:** the restore PATCH is `200`; the totals return to the live
`customer-a` subset (**64** product / **10** service on 2026-12-30; 60 / 30 at
the 2026-12-29 baseline); `galaxy-pm` reads the order `200` again and `pm-3`
`403` again; the assignment delete is `HTTP/2 204`. Re-running the beats starts
from the original seed state.

## Gate and error reasons in this demo

| Reason | Status | Where it appears in the beats |
|---|---|---|
| `Forbidden` | 403 | Beat 3 (other customer, no customer), Beat 4 (service order, `productOrderId` filter, decomposition), Beat 6 (PM audit history), Beat 7 (before/after the flip) |
| `NotFound` | 404 | Beat 1 (unknown project-linked order ids), Beat 3 (unknown order id), Beat 4 (decomposition of an unknown product order) |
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
- **Counts are live, not snapshots:** dev grew from the 2026-12-29 validated
  baseline (384 product orders, 60 `customer-a`, 100 service orders, 30
  `customer-a`, 121 projection own rows) to the 2026-12-30 measured state (395
  product orders, 64 `customer-a`, 185 service orders, 10 `customer-a`, 132 own
  rows / 0 inherited) as release smokes added orders; the smoke script and the
  cloud-gated tests derive every expected count at run time from live admin
  reads and the projection (no hard-coded totals). The teaching point is the
  same: a customer-scoped read returns only the assigned-customer subset, and
  the totals count only what is visible.
- **Latency is measured baseline-adjusted:** the read budgets are on service
  latency — per-request HTTP round trip minus the same-run unauthenticated API
  Gateway baseline p50 to the same ordering API host (`adjusted = max(0,
  sample − baseline_p50)`); raw, baseline and adjusted p50/p95 are recorded.
  On 2026-12-30 the operator-host baseline was ~137 ms; handler-added p50 was
  ~108 ms collection / ~46 ms single and raw p95 was within every budget
  (deploy finding D4; the design NFRs use the baseline-adjusted definition).
- **Accepted limitations to call out:** no customer search filter, Studio
  Orders/Umbrella pages or order contents (roadmap rows 30–31); no event for a
  scope change; a `relatedParty` PATCH on a project-linked order leaves the
  project with the original customer while the original PM receives 403 from
  the Portal read; on current dev the customer-a project has no customer-a
  umbrella/child pair and 14 of its 26 linked orders are unknown/no-customer
  (the smoke and cloud checks assert per-order spec-correct 200/403/404, and
  the umbrella/child rule is covered by the unit/contract/security fixtures);
  the static backfill covers 4 revision hops (the runtime PATCH recopies the
  full graph); the policy store validation stays `OFF`; no UI, write-path, MCP
  or agent change.
- **AI agents and live onboarding:** no MCP tools exist for these order reads,
  so no agent or model profile changes; any future tool calling these endpoints
  with a user's token inherits the handler rule (the tool cannot bypass the
  decision). No outbound call, connector, mapping or simulator changes — the
  integration hub is untouched; SSRF surface unchanged.
