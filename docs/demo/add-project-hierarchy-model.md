# Demo: add-project-hierarchy-model — the release-driven project hierarchy

**Change `add-project-hierarchy-model`** (initiative
`consolidate-requirements-and-close-stakeholder-gaps`). A viewer watches a
multi-site enterprise order arrive as an **umbrella order** — accepted, but
**not fulfilled itself** (no service orders) — and the customer project it
creates. A program manager splits the project into **rollout groups** (one with
its own project manager), puts the sites into **releases**, and releases the
first batch: the sites move `unreleased → released`, and a freshly released
site already exposes the **`inFlightChange`** path (not `changeOrder`). A child
order naming an **unreleased** site is **rejected** naming the site and its
state; child orders carrying the agreement, parent and project references and
naming **released** sites walk the fulfillment chain while the umbrella **rolls
up** to `inProgress` then `completed`, each change publishing a parent **and** a
child event. A revision supplementing a child order is a **child-order
revision** that leaves the roll-up unchanged; finally a revision changing the
bandwidth of an **already-released** site on the umbrella is **rejected** with
`inFlightChange` named, while a revision naming an **unreleased** site is
**accepted in place**.

The demo is a curl walkthrough against the deployed dev environment (~5
minutes of beats; the setup below is done once beforehand). Every step names
the API action and its expected observable result. The CPQ simulator templates
are the ones seeded by task 5.1 (`tpl-umbrella-order`, `tpl-child-order`).

## Setup (before the demo)

- Stacks deployed in the **unchanged** order (`docs/runbooks/deploy-dev.md`
  §3t): `Foundation → Identity → ComponentIdentities → EventHub → PartyAccount
  → ProductOrdering → ProjectManagement`. `infra/cdk-outputs.dev.json` carries
  `ApiEndpoint` (ProductOrdering, ProjectManagement, CpqSimulator,
  PartySimulator, PartyAccount, EventHub, Identity).
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`).
- Two access tokens:
  - `ADMIN_TOKEN` — the `galaxy-admin` user (hosted UI, copy the access token);
  - `PM_TOKEN` — the `galaxy-pm` user, the delivered PM→**customer-a**
    assignment. Note its `sub` claim as `PM_SUB` (the user id the own-PM
    command names).
- **Resolve the demo customer.** The hierarchy templates name the agreement
  demo customer `cust-1` (a party to `agr-1`). Seed it into the party
  simulator (vendor data API, unauthenticated) and project it into
  party-account so the order-feed projection resolves it instead of
  dead-lettering:

  ```bash
  PARTY_SIM_URL=<PartySimulator ApiEndpoint output>
  curl -s -X POST "$PARTY_SIM_URL/customers" -H "Content-Type: application/json" \
    -d '{"externalId": "cust-1", "name": "Acme Enterprises", "status": "active"}' \
    | python3 -c 'import json,sys; print(json.load(sys.stdin).get("id","exists"))'

  PA_URL=<PartyAccount ApiEndpoint output>
  curl -s -X POST "$PA_URL/galaxy/party-account/v1/syncRun" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: demo-hier-sync-$(uuidgen)" \
    -d '{"scope": "all"}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["status"])'
  ```

  **Expected:** the customer create returns `201` (or reports the record
  exists); the sync returns `completed`.
- **Scope the program manager to the demo customer.** The project's customer is
  `cust-1`; assign `galaxy-pm` to it (additive — the delivered customer-a
  assignment is untouched) so the PM can manage the project:

  ```bash
  ID_URL=<Identity ApiEndpoint output>
  ID_BASE="$ID_URL/tmf-api/identityAccessManagement/v1"
  curl -s -X POST "$ID_BASE/customerAssignment" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: demo-hier-assign-$(uuidgen)" \
    -d "{\"user\": {\"id\": \"$PM_SUB\"}, \"customer\": {\"id\": \"cust-1\"}}" \
    | python3 -c 'import json,sys; print(json.load(sys.stdin).get("id","ok"))'
  ```

  **Expected:** `201` — effective for the very next policy decision, no
  redeploy.
- **Point the CPQ simulator at the real product-ordering endpoint** (the
  change-3 repoint seam; usually already done):

  ```bash
  SIM_URL=<CpqSimulator ApiEndpoint output>
  SIM_BASE="$SIM_URL/_sim/cpq"
  PO_URL=<ProductOrdering ApiEndpoint output>
  curl -s -X PUT "$SIM_BASE/config" -H "Authorization: Bearer $ADMIN_TOKEN" \
    -H "Content-Type: application/json" -d "{\"targetUrl\": \"$PO_URL\"}" > /dev/null
  ```
- **Register a hub listener** for the events (register with `component=` —
  board m-0082):

  ```bash
  HUB_URL=<EventHubApiUrl output>
  curl -s -X POST "$HUB_URL/tmf-api/event/v4/hub" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: $(uuidgen)" \
    -d '{"callback": "sqs:hier-demo", "query": "component=product-ordering"}' \
    | python3 -c 'import json,sys; print(json.load(sys.stdin).get("id","registered"))'
  ```

Shell shorthand for the beats:

```bash
PO_BASE="$PO_URL/tmf-api/productOrderingManagement/v5"
PM_BASE="$PM_URL/tmf-api/projectManagement/v5"   # PM_URL=<ProjectManagement ApiEndpoint output>
submit() { # submit <templateId> [relatedOrderId]
  local tpl="$1" rel="${2:-}"
  curl -s -X POST "$SIM_BASE/submissions" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: hier-$(uuidgen)" \
    -d "{\"templateId\": \"$tpl\"${rel:+, \"relatedOrderId\": \"$rel\"}}"
}
pm() { # pm <method> <path> [body]
  local m="$1" p="$2" b="${3:-}"
  curl -s -X "$m" "$PM_BASE$p" -H "Authorization: Bearer $PM_TOKEN" \
    -H "Content-Type: application/json" -H "Idempotency-Key: hier-$(uuidgen)" \
    ${b:+-d "$b"}
}
```

## Beat 1 — the umbrella order is accepted (0:45)

A CPQ-style agreement-path submission (agreement reference only, no
parent/project reference) is accepted as the project's **umbrella** order.

```bash
submit tpl-umbrella-order | jq '{status, responseStatus, orderId: .orderId}'
```

**Expected:** `status: completed`, `responseStatus: 201`, an `orderId` (the
umbrella, call it `PO_U`). Read it back and confirm the classification and the
**absence** of service orders:

```bash
curl -s "$PO_BASE/productOrder/$PO_U" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '{state, orderClassification, parentOrderReference, projectReference}'
```

**Expected:** `state: acknowledged`, `orderClassification: "umbrella"`,
`parentOrderReference` and `projectReference` **null** (an umbrella carries no
parent/project reference). The project-management projection creates the
customer's project and registers the three sites (`site-a`/`site-b`/`site-c`)
**unreleased**; service-ordering **excludes** the umbrella — no service orders,
no decomposition run, no event. Read the project id back (the projection is
asynchronous — allow a moment), then confirm the sites are unreleased:

```bash
PROJ=$(curl -s "$PM_BASE/customerProject?customerExternalId=cust-1" \
  -H "Authorization: Bearer $PM_TOKEN" | python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["id"])')
SITE_A=$(curl -s "$PM_BASE/projectSite?customerProjectId=$PROJ" -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; print([s["id"] for s in json.load(sys.stdin) if s["code"]=="site-a"][0])')
SITE_B=$(curl -s "$PM_BASE/projectSite?customerProjectId=$PROJ" -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; print([s["id"] for s in json.load(sys.stdin) if s["code"]=="site-b"][0])')
SITE_C=$(curl -s "$PM_BASE/projectSite?customerProjectId=$PROJ" -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; print([s["id"] for s in json.load(sys.stdin) if s["code"]=="site-c"][0])')

curl -s "$PM_BASE/projectSite?customerProjectId=$PROJ" -H "Authorization: Bearer $PM_TOKEN" \
  | jq '.[] | {code, releaseState, changePath}'
```

**Expected:** `PROJ` is the new project id; every site `releaseState:
"unreleased"`, `changePath: "inPlace"`. (`SITE_A`/`SITE_B`/`SITE_C` are the
site ids the later beats name.)

## Beat 2 — rollout groups, releases, and the first release (1:15)

The program manager creates two rollout groups, gives one its own project
manager, puts the sites into releases and releases the first.

```bash
# Two rollout groups.
pm POST /rolloutGroup '{"customerProjectId":"'"$PROJ"'","name":"North sites"}' | jq '{id, name}'
pm POST /rolloutGroup '{"customerProjectId":"'"$PROJ"'","name":"South sites"}' | jq '{id, name}'
# (RG_1, RG_2 = the returned ids)

# Give RG_1 its own project manager (must be an active PM assigned to cust-1).
pm POST /rolloutGroup/$RG_1/assignManager "{\"userId\":\"$PM_SUB\"}" | jq '{id, ownProjectManagerUserId}'

# Put the sites into groups, then into releases.
pm POST /rolloutGroup/$RG_1/assignSite "{\"siteId\":\"$SITE_A\"}" | jq '{id}'
pm POST /rolloutGroup/$RG_1/assignSite "{\"siteId\":\"$SITE_B\"}" | jq '{id}'
pm POST /rolloutGroup/$RG_2/assignSite "{\"siteId\":\"$SITE_C\"}" | jq '{id}'
pm POST /release '{"rolloutGroupId":"'"$RG_1"'","siteIds":["'"$SITE_A"'","'"$SITE_B"'"]}' | jq '{id, state}'
pm POST /release '{"rolloutGroupId":"'"$RG_2"'","siteIds":["'"$SITE_C"'"]}' | jq '{id, state}'
# (REL_1, REL_2 = the returned ids; both created `pending`)

# Release the first batch — atomically moves its sites unreleased -> released.
pm POST /release/$REL_1/release | jq '{id, state, releasedDate}'
```

**Expected:** the two groups are `201`; `assignManager` is `200` (RG_1 reports
`PM_SUB` as its own PM); the site assignments are `200`; both releases are
`201` in state `pending`; `releaseRelease` is `200` with state `released`. A
site released with **no child order yet** exposes `inFlightChange`, **not**
`changeOrder`:

```bash
curl -s "$PM_BASE/projectSite/$SITE_A" -H "Authorization: Bearer $PM_TOKEN" \
  | jq '{code, releaseState, changePath}'
```

**Expected:** `releaseState: "released"`, `changePath: "inFlightChange"` (the
site is released but has no active service yet). `SITE_C` (in the pending
REL_2) stays `unreleased` / `inPlace`.

## Beat 3 — a child order naming an unreleased site is rejected (0:45)

Point the child template at the **unreleased** site `site-c` (template-row
re-point, board m-0281 precedent — data, not code) and submit it.

```bash
aws dynamodb update-item --table-name cpq-simulator-state \
  --key '{"pk": {"S": "TEMPLATE#tpl-child-order"}, "sk": {"S": "TEMPLATE"}}' \
  --update-expression 'SET productOrder.place[0].code = :sc' \
  --expression-attribute-values '{":sc": {"S": "site-c"}}' \
  --profile aws-toolkit --region us-east-2 > /dev/null

submit tpl-child-order "$PO_U" | jq '{status, responseStatus, reason: .responseBody.reason, message: .responseBody.message}'
```

**Expected:** recorded `rejected`, `responseStatus: 409`, `reason:
SiteNotReleased`, message **naming `site-c` and its release state
`unreleased`**. No order is created, nothing is published.

## Beat 4 — child orders walk the chain; the umbrella rolls up (1:15)

Point the child template back at the **released** site `site-a` and at the
created project, then submit it. The child carries the parent, agreement and
project references.

```bash
aws dynamodb update-item --table-name cpq-simulator-state \
  --key '{"pk": {"S": "TEMPLATE#tpl-child-order"}, "sk": {"S": "TEMPLATE"}}' \
  --update-expression 'SET productOrder.place[0].code = :sc,
                       productOrder.projectReference.id = :pid' \
  --expression-attribute-values '{":sc": {"S": "site-a"}, ":pid": {"S": "'"$PROJ"'"}}' \
  --profile aws-toolkit --region us-east-2 > /dev/null

submit tpl-child-order "$PO_U" | jq '{status, responseStatus, orderId}'
# (PO_C = the child order id)
```

**Expected:** `201` — the child is accepted (all three references valid, the
site released). The child walks the delivered fulfillment chain (decomposition
→ service orders). Drive the child to `inProgress` with a fulfillment status
report; the umbrella **rolls up** `acknowledged → inProgress`, and the change
publishes the child's **and** the umbrella's `ProductOrderStateChangeEvent`:

```bash
curl -s -X POST "$PO_BASE/productOrder/$PO_C/fulfillmentStatusReport" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: hier-$(uuidgen)" -d '{"signal": "firstActivity"}' > /dev/null

curl -s "$PO_BASE/productOrder/$PO_U" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '{state, orderClassification}'
```

**Expected:** the umbrella reports `state: "inProgress"`. The listener queue
shows **one `ProductOrderStateChangeEvent` for the child and one for the
umbrella** (the parent roll-up rides the existing event — no new event type).

> Beats 5 and 6 run **while the umbrella is in flight** (`inProgress`) — a
> revision of a final-state order is rejected, so the child is completed only
> after them (the last step of this beat).

## Beat 5 — a child-order revision leaves the roll-up unchanged (0:30)

A revision supplementing the **in-flight child** order is classified as a
**child-order revision** — it inherits the child's references and does **not**
count in the roll-up.

```bash
curl -s -X POST "$PO_BASE/productOrder" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: hier-$(uuidgen)" \
  -d '{"externalId":[{"@type":"ExternalIdentifier","owner":"cpq-simulator","externalIdentifierType":"ProductOrder","id":"hier-child-rev-1"}],
       "productOrderItem":[{"id":"1","action":"modify","quantity":1,
         "product":{"@type":"ProductSpecificationRef","id":"2649e528-4c24-5fdf-a6b7-995c8d204650","version":"1",
           "productCharacteristic":[{"name":"bandwidthMbps","valueType":"integer","value":900}]}}],
       "orderRelationship":[{"@type":"ProductOrderRef","relationshipType":"supplements","id":"'"$PO_C"'"}],
       "parentOrderReference":{"@type":"ProductOrderRef","id":"'"$PO_U"'"},
       "agreementReference":{"@type":"AgreementRef","id":"agr-1"},
       "projectReference":{"@type":"CustomerProjectRef","id":"'"$PROJ"'"}}' \
  | jq '{responseStatus, orderClassification}'
```

**Expected:** `201` with `orderClassification: "childRevision"`. The umbrella's
roll-up is **unchanged** (still `inProgress`) — a revision is never a roll-up
child, and no parent event is published for it.

## Beat 6 — the umbrella revision path check (0:45)

A revision of the **umbrella** order (still `inProgress`, so not final) follows
the site release lifecycle path. The platform computes the sites whose ordered
scope the revision changes (a changed item digest marks **every** site the
order covers; a place-membership change marks the added/removed site) and checks
each in sorted site-code order — the first offending site is named.

**(a) A revision changing the ordered bandwidth is rejected** — the change
covers the already-released sites, and the first offending site (`site-a`,
`released`, no completed child yet — `inFlightChange`) is named:

```bash
curl -s -X POST "$PO_BASE/productOrder" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: hier-$(uuidgen)" \
  -d '{"externalId":[{"@type":"ExternalIdentifier","owner":"cpq-simulator","externalIdentifierType":"ProductOrder","id":"hier-umb-rev-bw"}],
       "productOrderItem":[{"id":"1","action":"modify","quantity":3,
         "product":{"@type":"ProductSpecificationRef","id":"2649e528-4c24-5fdf-a6b7-995c8d204650","version":"1",
           "productCharacteristic":[{"name":"bandwidthMbps","valueType":"integer","value":800}]}}],
       "place":[{"@type":"GeographicSite","name":"Site B","code":"site-b","status":"active"}],
       "orderRelationship":[{"@type":"ProductOrderRef","relationshipType":"supplements","id":"'"$PO_U"'"}],
       "agreementReference":{"@type":"AgreementRef","id":"agr-1"}}' \
  | jq '{responseStatus, reason, message}'
```

**Expected:** `409` `SiteChangePathRequired` — message **naming the first
changed-scope released site (`site-a`), its release state `released` and the
required path `inFlightChange`**; the umbrella is unchanged. (A released site
with a **live** child — every active service `completed` — would instead be
named with `changeOrder`.)

**(b) A revision naming an unreleased site is accepted in place** — adding a
**new** site (`site-d`, not yet registered in the project) while keeping the
ordered items unchanged changes only `site-d`'s scope, and a brand-new place is
treated as unreleased:

```bash
curl -s -X POST "$PO_BASE/productOrder" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: hier-$(uuidgen)" \
  -d '{"externalId":[{"@type":"ExternalIdentifier","owner":"cpq-simulator","externalIdentifierType":"ProductOrder","id":"hier-umb-rev-new"}],
       "productOrderItem":[{"id":"1","action":"add","quantity":3,
         "product":{"@type":"ProductSpecificationRef","id":"2649e528-4c24-5fdf-a6b7-995c8d204650","version":"1",
           "productCharacteristic":[{"name":"bandwidthMbps","valueType":"integer","value":1000}]}}],
       "place":[{"@type":"GeographicSite","name":"Site A","code":"site-a","status":"active"},
                {"@type":"GeographicSite","name":"Site B","code":"site-b","status":"active"},
                {"@type":"GeographicSite","name":"Site C","code":"site-c","status":"active"},
                {"@type":"GeographicSite","name":"Site D","code":"site-d","status":"active"}],
       "orderRelationship":[{"@type":"ProductOrderRef","relationshipType":"supplements","id":"'"$PO_U"'"}],
       "agreementReference":{"@type":"AgreementRef","id":"agr-1"}}' \
  | jq '{responseStatus, orderClassification}'
```

**Expected:** `201` with `orderClassification: "umbrellaRevision"` — the change
is confined to the **unreleased** (brand-new) site `site-d`, so it is **accepted
and applied in place**; no released site's scope changes. (An existing
unreleased site such as `site-c` behaves the same — a change confined to
unreleased sites is accepted in place.)

## Beat 4 (continued) — the umbrella completes (0:15)

With the revisions shown, complete the child; the umbrella rolls up
`inProgress → completed`.

```bash
curl -s -X POST "$PO_BASE/productOrder/$PO_C/fulfillmentStatusReport" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: hier-$(uuidgen)" -d '{"signal": "workComplete"}' > /dev/null

curl -s "$PO_BASE/productOrder/$PO_U" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '{state, orderClassification}'
```

**Expected:** the umbrella reports `state: "completed"` (every child
`completed`), with one more parent + child `ProductOrderStateChangeEvent` pair.

## Talking points

- **TMF standards:** the umbrella/child relation rides TMF622 `ProductOrder`
  with **declared Galaxy extensions** (`orderClassification`,
  `parentOrderReference`, `projectReference`); the new `rolloutGroup`/`release`
  resources and the extended `projectSite` read follow TMF630 conventions;
  events are TMF688 hub/listener CloudEvents.
- **Catalog-driven, model-level:** the hierarchy is data (orders, groups,
  releases, site state) — no new code path per product; an umbrella order is
  planning scope fulfilled **only** through its child orders.
- **Sync + async on every edge:** every command (rolloutGroup, release, order
  intake) is accepted over both the sync REST and the async command/queue
  entries with one idempotent handler.
- **The site release lifecycle:** `unreleased → released` is the gate; the
  **derived** `changePath` (`inPlace` / `inFlightChange` / `changeOrder`) tells
  CPQ how a change must travel — in place, as an in-flight child revision, or
  as a new change order. `live` is a condition, never stored.
- **Live onboarding / no deploy:** the CPQ templates and the customer/PM
  assignments are **data** — re-pointed at runtime (board m-0281), no
  redeployment.
- **Fail closed:** a child order naming an unreleased site, a final umbrella,
  or a released/live site's scope is rejected with a TMF `409`/`400` naming the
  reason; an unavailable project-management read fails intake with `503
  ProjectManagementUnavailable` and nothing is stored.

## Cleanup (optional)

Restore the child template's site to `site-a` and remove the demo assignments
if a later demo needs the delivered state:

```bash
aws dynamodb update-item --table-name cpq-simulator-state \
  --key '{"pk": {"S": "TEMPLATE#tpl-child-order"}, "sk": {"S": "TEMPLATE"}}' \
  --update-expression 'SET productOrder.place[0].code = :sc' \
  --expression-attribute-values '{":sc": {"S": "site-a"}}' \
  --profile aws-toolkit --region us-east-2 > /dev/null
```

## Links

- Change: `openspec/changes/archive/2026-12-29-add-project-hierarchy-model/` (proposal › Demo
  story, design › Workflows, specs for `product-ordering` /
  `project-management` / `service-ordering`).
- Component READMEs: `services/product-ordering/README.md` › Project hierarchy
  model; `services/project-management/README.md` › Release-driven hierarchy;
  `services/service-ordering/README.md` › Umbrella exclusion;
  `simulators/cpq/README.md` › The project-hierarchy templates.
- Contracts: `contracts/openapi/product-ordering.yaml` (1.4.0),
  `contracts/openapi/project-management.yaml` (1.5.0),
  `contracts/asyncapi/product-ordering.yaml` (1.1.0),
  `contracts/asyncapi/project-management.yaml` (1.3.0).
- Operator gate (deploy order, SSM parameter, smoke checks):
  `docs/runbooks/deploy-dev.md` §3t.
