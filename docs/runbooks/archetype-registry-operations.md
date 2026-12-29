# Runbook: archetype and modifier registry operations

Operates the archetype/modifier registry and modifier-aware pattern resolution
delivered by `add-archetype-registry`: the `archetype`, `modifier` and
`archetypeResolution` operations in `service-catalog` (TMF633 base + Galaxy
extensions) and the required `archetype` + `modifiers` declaration on every
product specification version in `product-catalog` (TMF620). The registry holds
the six baseline **archetypes**, the eight **modifier** definitions and the
soft-PONR milestone configuration; resolution answers which published
fulfillment pattern and which point-of-no-return milestone apply to a product
specification version. Defined by ADRs
[`0034`](../adr/0034-archetype-and-modifier-registry-service-catalog.md) and
[`0035`](../adr/0035-catalog-registry-validation-edges-forwarded-token.md).

A **service designer** (Cedar `manageArchetypeRegistry`) creates, edits and
retires archetype/modifier definitions; a **catalog manager** (Cedar
`manageProductSpecification`) declares an archetype and modifiers on a product
specification version; **reads and resolution** are open to any authenticated
caller. Definitions take effect for the next resolution immediately — there is
no cache, no versioning and no promotion anywhere in the write-to-visible
path.

> **Deployment note:** automated deployment is disabled (`stages.deploy =
> false` in `.factory/config.json`). The stacks are deployed by a human
> following `docs/runbooks/deploy-dev.md`; `Galaxy-dev-ServiceCatalog` carries
> migrations `0055`–`0066` and creates the SSM parameter
> `/galaxy/<env>/service-catalog/api-endpoint` and the Cedar policy
> `name/serviceCatalogManageArchetypeRegistry`; `Galaxy-dev-ProductCatalog`
> carries migrations `0030`–`0033`. See the change's
> `openspec/changes/archive/2026-12-28-add-archetype-registry/factory/log.md` for stage status.

## 0. Prerequisites

- Both catalog stacks deployed (`docs/runbooks/deploy-dev.md`);
  `infra/cdk-outputs.dev.json` carries the `ApiEndpoint` outputs of
  `Galaxy-dev-ProductCatalog` and `Galaxy-dev-ServiceCatalog`.
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`).
- Access tokens: `DESIGN_TOKEN` (a caller with the `serviceDesigner` role —
  `galaxy-admin` works via the `adminFullAccess` blanket), `CATALOG_TOKEN` (a
  caller with the `catalogManager` role — `galaxy-admin` works), and `PM_TOKEN`
  (`galaxy-pm`, no catalog role) for the 403 check.

  ```bash
  PC_URL=<Galaxy-dev-ProductCatalog ApiEndpoint output>
  SC_URL=<Galaxy-dev-ServiceCatalog ApiEndpoint output>
  PC_BASE="$PC_URL/tmf-api/productCatalogManagement/v5"
  SC_BASE="$SC_URL/tmf-api/serviceCatalogManagement/v5"

  WEB_CLIENT_ID=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Identity']['UserPoolClientId'])")
  ADMIN_PASSWORD=$(aws secretsmanager get-secret-value \
    --secret-id galaxy/dev/identity/admin-user-password \
    --query SecretString --output text --profile aws-toolkit --region us-east-2)
  ADMIN_TOKEN=$(aws cognito-idp initiate-auth \
    --auth-flow USER_PASSWORD_AUTH --client-id "$WEB_CLIENT_ID" \
    --auth-parameters USERNAME=galaxy-admin,PASSWORD="$ADMIN_PASSWORD" \
    --query AuthenticationResult.AccessToken --output text \
    --profile aws-toolkit --region us-east-2)
  DESIGN_TOKEN="$ADMIN_TOKEN"   # a serviceDesigner-group user's token works too
  CATALOG_TOKEN="$ADMIN_TOKEN"  # a catalogManager-group user's token works too
  ```

## 1. Read the registry

```bash
# Active archetypes (six seeded); X-Total-Count is the filtered total:
curl -s "$SC_BASE/archetype?status=active&limit=50" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  | jq '.[] | {id, code, name, ponrMilestone, applicableModifiers}'

# One archetype by code, with attribute selection (top-level allow-list):
curl -s "$SC_BASE/archetype?code=managed-hardware-service&fields=id,code,name,pattern,ponrMilestone,applicableModifiers,patternVariants" \
  -H "Authorization: Bearer $DESIGN_TOKEN"

# Active modifier definitions (eight seeded):
curl -s "$SC_BASE/modifier?status=active&limit=50" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  | jq '.[] | {code, valueType, allowedValues, minimum, maximum, status}'
```

`GET /archetype` and `GET /modifier` accept `offset`/`limit`, `fields=`,
`status` (`active` | `retired`, exact) and `code` (exact, case-sensitive;
combinable). `X-Total-Count` is the filtered total, `X-Result-Count` the page
size (`curl -si … | grep -i x-`). Retired definitions remain readable and
appear in unfiltered retrieval; `status=active` excludes them. An invalid
`status` filter, non-integer/negative `offset`, out-of-range `limit` or
unknown `fields=` attribute is `400 InvalidInput` naming the parameter — never
an empty 200. A `GET /archetype/{id}` or `GET /modifier/{id}` with an unknown
or non-UUID id is `404 NotFound`.

## 2. Add an archetype over a newly published pattern

An archetype references **published** fulfillment-pattern versions only: the
base pattern and every variant pattern must carry **exactly one** PONR-flagged
step with a non-empty `name`, and the archetype's default `ponrMilestone` (and
each variant's effective milestone) must equal that step's name. A pattern
referenced by an active archetype is **reserved**: another active archetype
cannot reference it.

### 2.1 Find the seeded CFS and a published pattern to start from

```bash
MH_ID=$(curl -s "$SC_BASE/archetype?code=managed-hardware-service" \
  -H "Authorization: Bearer $DESIGN_TOKEN" | jq -r '.[0].id')
MH_BASE_PATTERN=$(curl -s "$SC_BASE/archetype/$MH_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" | jq -r '.pattern.id')
CONSTRUCTION_PATTERN=$(curl -s "$SC_BASE/archetype/$MH_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" | jq -r '.patternVariants[0].pattern.id')
CFS_ID=$(curl -s "$SC_BASE/fulfillmentPattern/$MH_BASE_PATTERN" \
  -H "Authorization: Bearer $DESIGN_TOKEN" | jq -r '.serviceSpecification.id')
```

The seeded `Managed SD-WAN Site` CFS already carries the Act-1 pattern
(version 1) and the seven registry seed patterns (versions 2–8).

### 2.2 Create the new pattern version (draft), dry-run it, publish it

```bash
# 1) Copy a published pattern into a new draft version under the same CFS.
curl -si -X POST "$SC_BASE/fulfillmentPattern" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: mh-construction-v2-$(uuidgen)" \
  -d "{
    \"name\": \"Managed Hardware + Service - Construction v2\",
    \"serviceSpecification\": {\"id\": \"$CFS_ID\"},
    \"copyFrom\": {\"id\": \"$CONSTRUCTION_PATTERN\"}
  }" | head -5
NEW_PATTERN_ID=<id from the 201 response>

# 2) draft -> test.
curl -s -X PATCH "$SC_BASE/fulfillmentPattern/$NEW_PATTERN_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"lifecycleStatus": "test"}'

# 3) Dry-run the exact current content (publish requires a matching dry run).
curl -s -X POST "$SC_BASE/fulfillmentPattern/$NEW_PATTERN_ID/dryRun" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"sampleOrderItem": {"productSpecificationVersionId": "2649e528-4c24-5fdf-a6b7-995c8d204650",
                          "characteristics": {"bandwidthMbps": 500},
                          "sites": [{"id": "site-A"}]}}'

# 4) test -> published.
curl -s -X PATCH "$SC_BASE/fulfillmentPattern/$NEW_PATTERN_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"lifecycleStatus": "published"}'
```

**Expected:** create `201` (`draft`, `dryRunValidated: false`, version `max+1`
for the CFS — 9 on a fresh environment); `test` `200`; dry run `200` with a
plan preview (the copied two-step pattern expands to 2 items, the PONR step
flagged `ponr: true`); publish `200` with `lifecycleStatus: "published"` and
`dryRunValidated: true`. Publishing without the matching dry run is `409
DryRunRequired`.

### 2.3 Create the archetype

```bash
curl -si -X POST "$SC_BASE/archetype" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: archetype-ship-and-bill-$(uuidgen)" \
  -d "{
    \"code\": \"ship-and-bill\",
    \"name\": \"Ship & Bill\",
    \"description\": \"Hardware-only sale fulfilled by shipment and billing.\",
    \"pattern\": {\"id\": \"$NEW_PATTERN_ID\"},
    \"ponrMilestone\": \"Construction complete\",
    \"applicableModifiers\": [\"billingModel\", \"buildRequired\"]
  }" | head -5
SHIP_ID=<id from the 201 response>
```

**Expected:** `201` + `Location: …/archetype/<uuid>`; the body carries
`id`, `href`, `@type: "Archetype"`, `code`, `name`, `status: "active"`,
`pattern {id, href, @type: FulfillmentPatternRef}`, `ponrMilestone`,
`applicableModifiers`, `createdAt`, `updatedAt`. One immutable audit record
(`action: created`, `environment: dev`) and exactly one
`galaxy.service-catalog.ArchetypeStateChangeEvent` (status `active`) were
written in the same transaction. A create without `Idempotency-Key` is `400
MissingIdempotencyKey`; a replay with the same key returns the original result
and creates nothing new.

Create-time validation (all → `400 InvalidInput` naming the offender, nothing
stored, no event):

| Input | Rejection |
|---|---|
| any key outside `{code, name, description, pattern, ponrMilestone, applicableModifiers, patternVariants}` — including `status`, `id`, `href`, timestamps | 400 naming the key |
| `code` outside `^[a-z][a-z0-9-]{0,63}$`; empty/oversized `name` (≤ 256) or `description` (≤ 2000); empty or > 20 `applicableModifiers`; > 20 variants | 400 naming the field |
| unknown / `draft` / `test` / `retired` pattern | 400 naming the pattern id and its state |
| pattern with zero, multiple or unnamed PONR-flagged step | 400 naming the pattern and step(s) |
| `ponrMilestone` / variant override not equal to the pattern's PONR step name | 400 naming the milestone, pattern and variant |
| unknown/retired `applicableModifiers` code | 400 naming the code and state |
| empty, non-applicable, integer-modifier, duplicate-modifier or disallowed-value variant condition | 400 naming the variant, modifier and value |
| two variant conditions that can both match | 400 naming both conditions and the shared modifier |
| pattern referenced by another active archetype | 400 naming the pattern and the other archetype (`Fulfillment pattern '<id>' is reserved by active archetype '<code>'`) |
| duplicate `code` (irrespective of status) | 409 `StateConflict` naming the existing definition |

## 3. Edit variant rules and PONR milestones

`PATCH /archetype/{id}` and `PATCH /modifier/{id}` take
`application/merge-patch+json`. Allow-list for an archetype: `{name,
description, pattern, ponrMilestone, applicableModifiers, patternVariants,
status}` — any other key (including the immutable `code`) is a `400` naming the
key in every state; `null` values are rejected; arrays are replaced
**wholesale** when present. Modifier allow-list: `{name, description, effect,
allowedValues, minimum, maximum, status}` (`code` and `valueType` immutable).

```bash
# Add a modifier-conditioned variant to ship-and-bill (its own base pattern,
# condition buildRequired=yes, override Construction complete):
curl -s -X PATCH "$SC_BASE/archetype/$SHIP_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d "{
    \"patternVariants\": [
      {\"condition\": [{\"modifier\": \"buildRequired\", \"value\": \"yes\"}],
       \"pattern\": {\"id\": \"$NEW_PATTERN_ID\"},
       \"ponrMilestone\": \"Construction complete\"}
    ]
  }" | jq '{code, status, patternVariants, updatedAt}'

# A milestone that does not name the base pattern's PONR step is refused:
curl -si -X PATCH "$SC_BASE/archetype/$SHIP_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"ponrMilestone": "Install scheduled"}' | head -2
```

**Expected:** the first patch `200` with the updated `patternVariants`, **no
event**, and one `updated` audit record with prior/new values. To change a
default milestone for real, reference a pattern whose PONR step has the new
name (author/publish it per §2.2) and patch `pattern` + `ponrMilestone`
together. The second call is `400 InvalidInput` naming `ponrMilestone`, the
pattern id and its PONR step name; nothing changed.

To move a seeded archetype's variant to a different pattern (as the demo
script does for `managed-hardware-service`), first publish a fresh pattern
version per §2.2 — a pattern already referenced as base or variant by another
active archetype is **reserved** (`400` naming the pattern and the other
active archetype). Patch the seed archetype's `patternVariants` with the new
pattern id and a matching override; the edit is a guarded edit (see below) and
takes effect for the next resolution immediately.

Guard rules for edits:

- An archetype edit touching `applicableModifiers`, `ponrMilestone`, `pattern`
  or `patternVariants` (and a retirement) first re-reads product-catalog's
  **active** product specifications in **every environment**. If an active
  declaration would become invalid, the edit is `409 StateConflict` naming the
  active specification version (state unchanged, no audit, no event). If
  product-catalog cannot be reached the edit is `503 UpstreamUnavailable`
  naming product-catalog, nothing stored.
- A modifier value-domain edit (`allowedValues`, `minimum`, `maximum`) works
  the same way against active declarations; in addition, removing an
  `allowedValues` entry used by an active archetype's variant condition is
  `409 StateConflict` naming the archetype.
- A content-only edit (`name`, `description`; `effect` on a modifier) does
  **not** read product-catalog and publishes no event; it is still audited
  with prior/new values.
- Re-applying the current `status` (`active → active`, `retired → retired`) is
  a `200` no-op with no event (content edits in the same patch still apply).
  `retired → active` is `409 StateConflict` — retirement is final.

## 4. Retire definitions (and what is refused)

```bash
# Retire an archetype that no active specification declares:
curl -si -X PATCH "$SC_BASE/archetype/$SHIP_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"status": "retired"}' | head -3

# Refused: retiring a modifier listed by an active archetype
# (managed-hardware-service lists install, siteBound, ...):
INSTALL_ID=$(curl -s "$SC_BASE/modifier?code=install" \
  -H "Authorization: Bearer $DESIGN_TOKEN" | jq -r '.[0].id')
curl -si -X PATCH "$SC_BASE/modifier/$INSTALL_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"status": "retired"}' | head -2

# Refused: retiring a published pattern referenced by an archetype
# (managed-hardware-service's base pattern is referenced as its base):
curl -si -X PATCH "$SC_BASE/fulfillmentPattern/$MH_BASE_PATTERN" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"lifecycleStatus": "retired"}' | head -2

# No DELETE route exists — retire-never-delete is structural:
curl -si -X DELETE "$SC_BASE/archetype/$SHIP_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" | head -1
```

**Expected:** retirement `200` with `status: "retired"`, one immutable audit
record (`action: lifecycleTransition`, `environment: dev`) and exactly one
`ArchetypeStateChangeEvent` (status `retired`) / `ModifierStateChangeEvent`
written in the same DSQL transaction; the definition stays readable and leaves
the `status=active` view immediately. Refusals: modifier retirement is `409
StateConflict` naming the active archetype (modifier stays `active`); pattern
retirement is `409 StateConflict` naming `managed-hardware-service` (pattern
stays `published`, no `FulfillmentPatternStateChangeEvent`); a `DELETE` (or
`PUT`) on `/archetype/{id}` or `/modifier/{id}` matches no route and answers
the TMF `404 NotFound`. Retiring an archetype declared by an active
specification is `409 StateConflict` naming that specification version.
Retirement is final: `PATCH {"status": "active"}` on a retired definition is
`409 StateConflict`.

> **Seeded archetypes are referenced by seeded specs.** The seeded active
> product specifications declare `managed-hardware-service`,
> `dedicated-connectivity` and `pure-service`; retiring one of those
> archetypes is refused until every active declaration is moved to another
> archetype. Retire definitions you created for a test.

## 5. Run resolution for a product specification version

### 5.1 Declare (or correct) the product specification's declaration

```bash
# Create a draft product specification with the required declaration
# (catalogManager token; Idempotency-Key required):
curl -si -X POST "$PC_BASE/productSpecification" \
  -H "Authorization: Bearer $CATALOG_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: psv-managed-sdwan-$(uuidgen)" \
  -d '{
    "name": "Managed SD-WAN",
    "description": "Managed SD-WAN product specification.",
    "familyName": "Managed SD-WAN",
    "archetype": "managed-hardware-service",
    "modifiers": [
      {"modifier": "siteBound", "value": "yes"},
      {"modifier": "equipmentOwnership", "value": "rental"},
      {"modifier": "delivery", "value": "onNet"},
      {"modifier": "buildRequired", "value": "no"},
      {"modifier": "billingModel", "value": "flatRecurring"},
      {"modifier": "install", "value": "self"},
      {"modifier": "highAvailability", "value": "no"},
      {"modifier": "quantitySeat", "minimum": 1, "maximum": 50}
    ]
  }' | head -5
PSV_ID=<id from the 201 response>

# Correct the declaration while the version is draft/test (arrays replace wholesale):
curl -s -X PATCH "$PC_BASE/productSpecification/$PSV_ID" \
  -H "Authorization: Bearer $CATALOG_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"modifiers": [
        {"modifier": "siteBound", "value": "yes"},
        {"modifier": "equipmentOwnership", "value": "rental"},
        {"modifier": "delivery", "value": "offNet"},
        {"modifier": "buildRequired", "value": "yes"},
        {"modifier": "billingModel", "value": "flatRecurring"},
        {"modifier": "install", "value": "self"},
        {"modifier": "highAvailability", "value": "no"},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 50}
      ]} | jq '{id, archetype, modifiers, lifecycleStatus}'

# Read the declaration (also filterable: ?archetype=managed-hardware-service):
curl -s "$PC_BASE/productSpecification?archetype=managed-hardware-service&lifecycleStatus=active&fields=id,name,version,archetype,modifiers" \
  -H "Authorization: Bearer $CATALOG_TOKEN"
```

**Expected:** create `201` (`draft`), the response carrying `archetype` and
the normalised (sorted) `modifiers`; no event. The declaration must contain
exactly one entry per modifier the archetype applies (`managed-hardware-service`
applies all eight); a missing modifier is `400 InvalidInput` (`modifier
'<code>' is required by archetype '<archetype>'`), a disallowed value is `400
naming the modifier and value` (`Modifier 'install' value 'sneaky' is not
allowed; allowed: self, pro, takeover, none`), an unknown/retired archetype or
modifier is `400` naming the code and state. An active or retired version's
declaration is immutable (`409 StateConflict`); a transition to `test`/`active`
revalidates it (`409 StaleDeclaration` naming the item if the registry has
moved on, state unchanged, no event) and an unreachable registry is `503
UpstreamUnavailable` naming the archetype and modifier registry. Promotion
approval copies the declaration verbatim (no registry read); promotion
rollback revalidates the rollback point's declaration first.

### 5.2 Resolve

```bash
curl -si "$SC_BASE/archetypeResolution?productSpecificationVersionId=$PSV_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN"
```

**Expected:** `200` with the computed (never stored) resolution:
`productSpecificationVersionId`, `archetype {id, code, name}`, `modifiers`
(the version's stored declaration), `matchedVariant` (the variant rule or
`null`), `resolvedPattern {id, href, version, lifecycleStatus: "published"}`
and `ponrMilestone {name, stepId}` — the `stepId` is derived from the resolved
pattern's single PONR-flagged named step. Variant matching: every pair of a
variant's condition must equal the declared value; only enumerated
declarations participate; pairwise disjointness means at most one variant
matches (none → the base pattern). The query is read-only: no audit, no
outbox, no event, no idempotency key; it requires authentication only.

| Situation | Result |
|---|---|
| missing or empty `productSpecificationVersionId` | `400 InvalidInput` |
| malformed or unknown version id | `404 NotFound` (contract `ResolutionNotFound`) naming the version |
| declaration no longer matches the current registry (stale draft/test version) | `409 StaleDeclaration` naming the archetype/modifier/value |
| the version's archetype was retired (or no longer exists) | `409 StateConflict` / `409 StaleDeclaration` naming the archetype |
| product-catalog unreachable | `503 UpstreamUnavailable` naming product-catalog |

## 6. Events and recovery

| Event (`type`) | Fires on | Payload |
|---|---|---|
| `galaxy.service-catalog.ArchetypeStateChangeEvent` | each successful archetype **create** (`active`) and **retirement** (`retired`) | `data.event.archetype = {id, code, name?, status}` |
| `galaxy.service-catalog.ModifierStateChangeEvent` | each successful modifier **create** (`active`) and **retirement** (`retired`) | `data.event.modifier = {id, code, name?, status}` |

Envelope: CloudEvents 1.0, `source = urn:galaxy:service-catalog`, `subject` =
definition id, `correlationid` extension = the acting request's effective id,
`id = data.eventId`, **no `orderid`** (not order-scoped). The outbox row is
written in `service_catalog_outbox` in the **same DSQL transaction** as the
state change and published after commit through the hub publish boundary with
the component's dedicated M2M client.

- **Published exactly once per accepted create/retirement; zero** for content
  edits, rejections (400/403/409/503), resolution and seeding.
- **Publish failures are never surfaced to the API caller** — the request has
  already committed and still succeeds (`PublishFailures` metric recorded).
- **Recovery:** the event-hub outbox sweeper republishes rows unpublished after
  about 60 s from `GALAXY_OUTBOX_TABLES` (`service_catalog_outbox`). Delivery
  is at-least-once; consumers **must dedupe on `data.eventId`** (equal to the
  envelope `id` and the outbox row id). No manual redrive or DLQ action is
  needed for the outbox path.
- **Subscription:** an external listener registers with the existing TMF688
  hub (`POST /hub` on the event-hub API) using the reliable
  `component=service-catalog` filter. No new consumer, queue or DLQ was added
  by this change.

## 7. Troubleshooting

| Status / `reason` | Cause | Action |
|---|---|---|
| `400 InvalidInput` | Closed payload/filter/query validation; archetype/modifier create or edit validation (unpublished pattern, PONR/milestone mismatch, inactive modifier, malformed/overlapping/inapplicable condition, invalid domain); product-catalog declaration validation on create/patch (missing/unknown/retired/inapplicable/duplicate modifier, disallowed value, invalid bounds); an unknown or immutable key; a `null` patch value; a missing/empty `productSpecificationVersionId` | The message names the offending pattern, step, milestone, modifier, value, archetype or key; correct the payload and retry. Nothing was stored, audited or published |
| `400 MissingIdempotencyKey` | A creation command (archetype, modifier, product specification, promotion request, pattern, reference-data entry) arrived without the required `Idempotency-Key` header | Send the header; a retry with the same key returns the original result |
| `401 Unauthorized` (`MissingToken`, `InvalidToken`, `ExpiredToken`, `InvalidTokenType`, `InvalidAudience`) | Missing, malformed, expired or wrong-audience access token | Re-authenticate; check the Cognito token audience against `GALAXY_AUTH_AUDIENCE` on the router Lambda |
| `403 Forbidden` | Cedar deny: no `serviceDesigner` for registry mutations (`manageArchetypeRegistry`), no `catalogManager` for product-specification mutations (`manageProductSpecification`), or the dev-only authoring forbid on non-dev product-catalog writes | Check the caller's `cognito:groups` (admin rides the `adminFullAccess` blanket). A denial is audited (`denied`); nothing changed, no event |
| `404 NotFound` | Unknown or non-UUID archetype/modifier id, unknown product specification id (reads and single GETs) | Verify the id from the collection or from the create's `Location`; malformed ids are the same 404 (no information leak) |
| `404 NotFound` (contract `ResolutionNotFound`) | Resolution called with an unknown or malformed `productSpecificationVersionId` | The message names the version. Verify the version id comes from a product specification create/read; no 500/503 for bad input |
| `409 StateConflict` | Duplicate archetype/modifier `code` on create (names the existing definition); reactivation of a retired definition; a guarded edit or retirement that would invalidate an active product-specification declaration in any environment (names the version or the active archetype/modifier state); an `allowedValues` edit invalidating an active archetype variant condition (names the archetype); retiring a modifier listed by an active archetype or a pattern referenced by any archetype (names the referrer); resolving a retired archetype; a declaration change on an active/retired product spec; an invalid lifecycle transition; an explicit-version conflict; the delivered promotion guards; a lost shared-guard-row race re-validated against the winner (names the winning archetype/pattern/modifier) | Fix the conflict or adjust the active declarations first; state unchanged, nothing stored/audited/published. See §3–§4 for the guard rules |
| `409 StaleDeclaration` | A transition to `test`/`active`, a promotion rollback, or a resolution found the declaration no longer matches the current registry (retired/unknown archetype or modifier, missing applicable modifier, disallowed value, out-of-range/inverted bounds) | The message names the archetype/modifier/value. For a draft/test version, patch the declaration (§5.1) and retry the transition; for a rollback, restore or accept that the rollback point is stale. State/promotion unchanged, no event/audit |
| `409 AlreadyProcessed`, `DryRunRequired`, `NotYetEffective`, `SelfApprovalDisallowed`, `PendingPromotionExists`, `NotPendingApproval`, `NotMostRecentPromotion`, `AlreadyRolledBack`, `SourceExpired` | Unchanged delivered product-catalog / promotion reasons (version conflict, publish without a matching dry run, activation before `validFrom`, promotion guards) | Same actions as the delivered catalog runbooks (`docs/runbooks/catalog-promotion-and-expiry.md`); nothing changed, no event |
| `500 InternalServerError` | Contained unexpected failure (generic message; no internal detail) | Correlate by the `X-Correlation-Id` response header in CloudWatch Logs; retry; report if persistent |
| `503 PolicyServiceUnavailable` | Verified Permissions unavailable — authorization fails closed on a mutation | Transient: retry. Sustained: check VP health; reads and resolution remain available |
| `503 UpstreamUnavailable` | Peer catalog unavailable: timeout, 5xx, 401/403, 3xx, malformed or oversize response. For product-catalog: SSM parameter `/galaxy/<env>/service-catalog/api-endpoint` missing/malformed or outside the pinned host/path allowlist. For service-catalog guards: the active-specification collection was not exhausted within the budget (10-page cap or shared 10 s deadline with `X-Total-Count` remaining > 0) or `X-Total-Count`/`X-Result-Count` missing or inconsistent. The message names the unavailable peer: **archetype and modifier registry** (product-catalog) or **product-catalog** (service-catalog) | Nothing stored/changed/audited/published. Retry once the peer is healthy. If the message names the registry and every declaration mutation fails, check the SSM parameter value and the `ProductCatalogApiFunction` `ssm:GetParameter` grant; if it names product-catalog, check the product-catalog API and the active-specification volume |
| `503 ServiceUnavailable` | DSQL OCC retries exhausted — including repeated conflicts on the shared `service_catalog_registry_guard` row — or DSQL unavailable | Retry; writes serialize on the guard row and re-validate on retry. Nothing stored, no outbox row |
| `503 CommandInProgress` | A concurrent duplicate idempotent command is still in progress | Retry with the same `Idempotency-Key`; the original result is returned |
| An event did not arrive | A post-commit hub publish failure is absorbed (the request already succeeded) | Wait for the event-hub outbox sweeper (republishes rows unpublished after ~60 s); consumers dedupe on `data.eventId`. Check the `PublishFailures` metric; no manual redrive is needed for the outbox path |

## Links

- Change: `openspec/changes/archive/2026-12-28-add-archetype-registry/` (proposal, design,
  tasks, `factory/threat-model.md`)
- ADRs: `docs/adr/0034-archetype-and-modifier-registry-service-catalog.md`,
  `docs/adr/0035-catalog-registry-validation-edges-forwarded-token.md`
- Component READMEs: `services/service-catalog/README.md` › Archetype and
  modifier registry; `services/product-catalog/README.md` › Archetype and
  modifier declaration
- Contracts: `contracts/openapi/service-catalog.yaml`,
  `contracts/openapi/product-catalog.yaml`,
  `contracts/asyncapi/service-catalog.yaml`
- Related runbooks: `docs/runbooks/catalog-promotion-and-expiry.md`,
  `docs/runbooks/reference-data-operations.md`,
  `docs/runbooks/deploy-dev.md`
- Demo script: `docs/demo/add-archetype-registry.md`
