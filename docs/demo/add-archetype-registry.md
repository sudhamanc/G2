# Demo: add-archetype-registry — archetypes, modifiers and pattern resolution

**The catalog-driven story:** a catalog manager declares a "Managed SD-WAN"
product specification with archetype `managed-hardware-service` and its eight
modifier values; resolution returns the base fulfillment pattern with the
soft-PONR milestone "Service activated". A second specification with
`buildRequired=yes` and `delivery=offNet` resolves to the seeded construction
variant pattern with the PONR milestone "Construction complete". The service
designer edits the archetype's variant to another published pattern and the
same specification resolves to the new pattern and milestone **immediately —
no code, no deploy**. The guard rails refuse a new archetype over another
active archetype's pattern, overlapping variant conditions, and a product
specification missing an applicable modifier or carrying a disallowed value —
each a TMF-shaped `400` naming the conflict, with nothing stored and no event.

The demo is a curl walkthrough against the deployed dev environment (~5
minutes). Every step below is one command with its expected result.

> **Status note (docs stage):** this script is written against the delivered
> handlers and contracts (`add-archetype-registry`; service-catalog 1228 and
> product-catalog 572 unit tests green). The registry contract/integration
> suites (tasks 8.1–8.4) and the human-gated dev deploy and smoke run (tasks
> 10.1–10.2, automated deployment disabled) land in the later pipeline stages.
> No UI, agent, MCP tool or simulator is part of this change — the walkthrough
> is API-level and needs no simulator scenario.

## Setup (before the demo)

- Stacks deployed in order (`docs/runbooks/deploy-dev.md`):
  `Galaxy-dev-ProductCatalog` (migrations `0030`–`0033`, the declaration
  columns, seed backfill and async index) then `Galaxy-dev-ServiceCatalog`
  (migrations `0055`–`0066`, the archetype/modifier tables, audit-check
  extension and registry guard row; the SSM parameter
  `/galaxy/dev/service-catalog/api-endpoint`; the Cedar policy
  `name/serviceCatalogManageArchetypeRegistry`). **No new stack, API, Lambda,
  queue or secret.**
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`).
- Two access tokens (the pattern from the other demos):
  - `CATALOG_TOKEN` — a caller holding the `catalogManager` role (the delivered
    `galaxy-admin` user works via the `adminFullAccess` blanket; a
    `catalogManager`-group user works via the dedicated policy);
  - `DESIGN_TOKEN` — a caller holding the `serviceDesigner` role (the same
    `galaxy-admin` user works; a `serviceDesigner`-group user works via the
    policy).
- **No new seed data needed:** the seed custom resources already carry the
  registry — six active archetypes, eight active modifier definitions and seven
  published patterns under the seeded CFS `Managed SD-WAN Site` (versions 2–8,
  each with a matching dry-run record). The product-catalog seeds carry valid
  declarations (backfilled by migration `0032` on an already-deployed
  environment).

Shell shorthand for the steps below:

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
CATALOG_TOKEN="$ADMIN_TOKEN"
DESIGN_TOKEN="$ADMIN_TOKEN"
```

Re-runs are safe: every create carries a fresh `Idempotency-Key`, product
specification versions are server-assigned (`version` increments per family)
and the archetype reads below look up ids by code. Step 6 edits the seeded
`managed-hardware-service` variant — the restore command is at the end.

## Steps and expected results

### 1. The registry is already live — seeded, no deploy (0:45)

```bash
curl -s "$SC_BASE/archetype?status=active&limit=50" \
  -H "Authorization: Bearer $DESIGN_TOKEN" | jq '.[] | {code, name, ponrMilestone}'

curl -s "$SC_BASE/archetype?code=managed-hardware-service" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  | jq '.[0] | {id, code, applicableModifiers, pattern, patternVariants}'

curl -s "$SC_BASE/modifier?status=active&limit=50" \
  -H "Authorization: Bearer $DESIGN_TOKEN" | jq '[.[] | .code]'
```

Capture the ids used later:

```bash
MH_ID=$(curl -s "$SC_BASE/archetype?code=managed-hardware-service" \
  -H "Authorization: Bearer $DESIGN_TOKEN" | jq -r '.[0].id')
MH_BASE_PATTERN=$(curl -s "$SC_BASE/archetype/$MH_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" | jq -r '.pattern.id')
MH_VARIANT_PATTERN=$(curl -s "$SC_BASE/archetype/$MH_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" | jq -r '.patternVariants[0].pattern.id')
```

**Expected:** six active archetypes (`shared-connectivity`,
`dedicated-connectivity`, `managed-hardware-service`,
`unified-communications`, `pure-service`, `professional-services`);
`managed-hardware-service` lists **all eight** `applicableModifiers` and one
`patternVariants` entry (`condition [{modifier: buildRequired, value: yes}]`
with `ponrMilestone: "Construction complete"`); the eight modifier codes are
`siteBound`, `equipmentOwnership`, `delivery`, `buildRequired`, `billingModel`,
`install`, `highAvailability`, `quantitySeat`. Talking point: the six
archetypes and eight modifier definitions are governed **data**, seeded in
final state — new vocabulary moves without a code release.

### 2. Catalog manager declares "Managed SD-WAN" — base modifiers (0:50)

```bash
curl -si -X POST "$PC_BASE/productSpecification" \
  -H "Authorization: Bearer $CATALOG_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-archetype-base-$(uuidgen)" \
  -d '{
    "name": "Managed SD-WAN",
    "description": "Managed SD-WAN product specification for the archetype-registry demo.",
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
PSV_BASE=<id from the response body>
```

**Expected:** `201` + `Location: …/productSpecification/<uuid>`; the body
carries `lifecycleStatus: "draft"`, `version: 1`, `archetype:
"managed-hardware-service"` and `modifiers` **normalised** (sorted by modifier
code: `billingModel`, `buildRequired`, `delivery`, `equipmentOwnership`,
`highAvailability`, `install`, `quantitySeat {minimum: 1, maximum: 50}`,
`siteBound`). Creation publishes no event. Talking point: the declaration is
the breaking change — every product specification now names its archetype and
one declaration per applicable modifier, validated synchronously against the
registry (at most two bounded GETs, caller's token forwarded, no cache).

### 3. Resolve the base pattern — "Service activated" (0:35)

```bash
curl -s "$SC_BASE/archetypeResolution?productSpecificationVersionId=$PSV_BASE" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  | jq '{archetype: .archetype.code, matchedVariant, resolvedPattern, ponrMilestone}'
```

**Expected:** `200` with `archetype: "managed-hardware-service"`,
`matchedVariant: null`, `resolvedPattern` = the seeded **Managed Hardware +
Service** base pattern (version 4, `lifecycleStatus: "published"`), and
`ponrMilestone: {name: "Service activated", stepId: "service-activated"}`.
Talking point: the registry stores milestone **names** only — the pattern is
the single source of truth for the PONR boundary, and resolution derives the
step id from the resolved pattern's single PONR-flagged named step. Read-only:
no audit, no outbox, no event.

### 4. A second specification — construction required, off-net (0:30)

```bash
curl -si -X POST "$PC_BASE/productSpecification" \
  -H "Authorization: Bearer $CATALOG_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-archetype-build-$(uuidgen)" \
  -d '{
    "name": "Managed SD-WAN - Build",
    "description": "Managed SD-WAN with construction required and off-net delivery.",
    "familyName": "Managed SD-WAN - Build",
    "archetype": "managed-hardware-service",
    "modifiers": [
      {"modifier": "siteBound", "value": "yes"},
      {"modifier": "equipmentOwnership", "value": "rental"},
      {"modifier": "delivery", "value": "offNet"},
      {"modifier": "buildRequired", "value": "yes"},
      {"modifier": "billingModel", "value": "flatRecurring"},
      {"modifier": "install", "value": "self"},
      {"modifier": "highAvailability", "value": "no"},
      {"modifier": "quantitySeat", "minimum": 1, "maximum": 50}
    ]
  }' | head -5
PSV_BUILD=<id from the response body>
```

**Expected:** `201` (draft). `delivery=offNet` is an allowed value; only the
`buildRequired=yes` pair matters for variant matching.

### 5. Resolve the construction variant — "Construction complete" (0:35)

```bash
curl -s "$SC_BASE/archetypeResolution?productSpecificationVersionId=$PSV_BUILD" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  | jq '{archetype: .archetype.code, matchedVariant, resolvedPattern, ponrMilestone}'
```

**Expected:** `200`; `matchedVariant` is the variant rule
`condition [{modifier: "buildRequired", value: "yes"}]` pointing at the seeded
construction pattern (`Managed Hardware + Service - Construction`, version 8);
`resolvedPattern.version: 8`, `lifecycleStatus: "published"`;
`ponrMilestone: {name: "Construction complete", stepId: "construction-complete"}`.
Talking point: variant conditions are disjoint conjunctions over applicable
enumerated modifiers (the integer `quantitySeat` never appears in a condition)
— deterministic: the same declaration and registry state always resolve the
same way.

### 6. Edit the variant to another published pattern — immediate, no deploy (1:15)

**6a. Publish a fresh pattern version** (copied from the seeded construction
pattern under the same CFS — the seeded CFS id comes from the base pattern):

```bash
CFS_ID=$(curl -s "$SC_BASE/fulfillmentPattern/$MH_BASE_PATTERN" \
  -H "Authorization: Bearer $DESIGN_TOKEN" | jq -r '.serviceSpecification.id')

curl -si -X POST "$SC_BASE/fulfillmentPattern" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-archetype-pattern-$(uuidgen)" \
  -d "{
    \"name\": \"Managed Hardware + Service - Construction v2\",
    \"serviceSpecification\": {\"id\": \"$CFS_ID\"},
    \"copyFrom\": {\"id\": \"$MH_VARIANT_PATTERN\"}
  }" | head -5
NEW_PATTERN=<id from the response body>
```

**Expected:** `201` draft, `version: 9` (server-assigned `max+1` for the CFS;
versions 1–8 are the seeded patterns), `dryRunValidated: false`.

Walk it to `published` (test → dry run of the exact current content → publish):

```bash
curl -s -X PATCH "$SC_BASE/fulfillmentPattern/$NEW_PATTERN" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"lifecycleStatus": "test"}'

curl -s -X POST "$SC_BASE/fulfillmentPattern/$NEW_PATTERN/dryRun" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/json" \
  -d "{\"sampleOrderItem\": {\"productSpecificationVersionId\": \"$PSV_BASE\",
                          \"characteristics\": {\"bandwidthMbps\": 500},
                          \"sites\": [{\"id\": \"site-A\"}]}}" \
  | jq '{itemCount, items: [.items[] | {stepId, ponr}]}'

curl -s -X PATCH "$SC_BASE/fulfillmentPattern/$NEW_PATTERN" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"lifecycleStatus": "published"}' \
  | jq '{id, version, lifecycleStatus, dryRunValidated}'
```

**Expected:** `test` → `200`; dry run → `200` (`itemCount: 2`, `prepare` with
`ponr: false` and `construction-complete` with `ponr: true`); publish → `200`
with `lifecycleStatus: "published"`, `version: 9`, `dryRunValidated: true`.
(Publishing without the matching dry run would be `409 DryRunRequired`.)

**6b. Point the archetype's variant at the new pattern:**

```bash
curl -s -X PATCH "$SC_BASE/archetype/$MH_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d "{
    \"patternVariants\": [
      {\"condition\": [{\"modifier\": \"buildRequired\", \"value\": \"yes\"}],
       \"pattern\": {\"id\": \"$NEW_PATTERN\"},
       \"ponrMilestone\": \"Construction complete\"}
    ]
  }" | jq '{code, status, patternVariants}'
```

**Expected:** `200` with `patternVariants[0].pattern.id == $NEW_PATTERN` and
override "Construction complete"; **no event** (a content edit), one `updated`
audit record with prior/new values. The edit is guarded: it re-reads the active
product specifications across all environments first — an edit invalidating an
active declaration would be `409 StateConflict` naming the version, and an
unreachable product catalog a fail-closed `503 UpstreamUnavailable` naming
product-catalog.

**6c. Re-resolve — the answer changes immediately:**

```bash
curl -s "$SC_BASE/archetypeResolution?productSpecificationVersionId=$PSV_BUILD" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  | jq '{matchedVariant: .matchedVariant.pattern.id,
         resolvedPattern: {id: .resolvedPattern.id, version: .resolvedPattern.version},
         ponrMilestone}'
```

**Expected:** `resolvedPattern.id == $NEW_PATTERN`, `resolvedPattern.version:
9`, `matchedVariant == $NEW_PATTERN`, `ponrMilestone: {name: "Construction
complete", stepId: "construction-complete"}` — the next resolution reflects
the edit, **no deploy, no restart**. Talking point: templates, patterns and
PONR configuration are data; the published pattern stays immutable, so the
resolved step id is stable.

### 7. The refusals — TMF 400 naming the conflict (0:45)

**7a. A new archetype over another active archetype's pattern:**

```bash
curl -si -X POST "$SC_BASE/archetype" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-archetype-refuse-pattern-$(uuidgen)" \
  -d "{
    \"code\": \"ship-and-bill\",
    \"name\": \"Ship & Bill\",
    \"pattern\": {\"id\": \"$MH_BASE_PATTERN\"},
    \"ponrMilestone\": \"Service activated\",
    \"applicableModifiers\": [\"billingModel\"]
  }" | head -2
```

**Expected:** `400 InvalidInput`, message naming the pattern and the active
archetype: `Fulfillment pattern '<MH_BASE_PATTERN>' is reserved by active
archetype 'managed-hardware-service'`. Nothing stored, no event (OM-ARC-01: a
new archetype needs its own published pattern; variations are modifiers and
pattern variants).

**7b. Two variant conditions that can both match:**

```bash
curl -si -X POST "$SC_BASE/archetype" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-archetype-refuse-overlap-$(uuidgen)" \
  -d "{
    \"code\": \"ship-and-bill-overlap\",
    \"name\": \"Ship & Bill Overlap\",
    \"pattern\": {\"id\": \"$MH_BASE_PATTERN\"},
    \"ponrMilestone\": \"Service activated\",
    \"applicableModifiers\": [\"billingModel\"],
    \"patternVariants\": [
      {\"condition\": [{\"modifier\": \"billingModel\", \"value\": \"flatRecurring\"}], \"pattern\": {\"id\": \"$MH_BASE_PATTERN\"}},
      {\"condition\": [{\"modifier\": \"billingModel\", \"value\": \"flatRecurring\"}], \"pattern\": {\"id\": \"$MH_BASE_PATTERN\"}}
    ]
  }" | head -2
```

**Expected:** `400 InvalidInput` naming both variant conditions and the shared
modifier: `Variant conditions 0 [billingModel=flatRecurring] and 1
[billingModel=flatRecurring] can both match (shared modifier: 'billingModel')`.
Nothing stored, no event.

**7c. A product specification missing an applicable modifier:**

```bash
curl -si -X POST "$PC_BASE/productSpecification" \
  -H "Authorization: Bearer $CATALOG_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-archetype-refuse-missing-$(uuidgen)" \
  -d '{
    "name": "Managed SD-WAN - Missing Modifier",
    "archetype": "managed-hardware-service",
    "modifiers": [
      {"modifier": "siteBound", "value": "yes"},
      {"modifier": "equipmentOwnership", "value": "rental"},
      {"modifier": "delivery", "value": "onNet"},
      {"modifier": "buildRequired", "value": "no"},
      {"modifier": "billingModel", "value": "flatRecurring"},
      {"modifier": "highAvailability", "value": "no"},
      {"modifier": "quantitySeat", "minimum": 1, "maximum": 50}
    ]
  }' | head -2
```

**Expected:** `400 InvalidInput`: `modifier 'install' is required by archetype
'managed-hardware-service'` — `install` is omitted from the eight applicable
modifiers. Nothing stored, no audit, no event.

**7d. A disallowed modifier value:**

```bash
curl -si -X POST "$PC_BASE/productSpecification" \
  -H "Authorization: Bearer $CATALOG_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-archetype-refuse-value-$(uuidgen)" \
  -d '{
    "name": "Managed SD-WAN - Disallowed Value",
    "archetype": "managed-hardware-service",
    "modifiers": [
      {"modifier": "siteBound", "value": "yes"},
      {"modifier": "equipmentOwnership", "value": "rental"},
      {"modifier": "delivery", "value": "onNet"},
      {"modifier": "buildRequired", "value": "no"},
      {"modifier": "billingModel", "value": "flatRecurring"},
      {"modifier": "install", "value": "sneaky"},
      {"modifier": "highAvailability", "value": "no"},
      {"modifier": "quantitySeat", "minimum": 1, "maximum": 50}
    ]
  }' | head -2
```

**Expected:** `400 InvalidInput`: `Modifier 'install' value 'sneaky' is not
allowed; allowed: self, pro, takeover, none`. Nothing stored, no audit, no
event.

### 8. Optional guard checks (0:25, if time)

```bash
# No token -> TMF 401 on every route (reads included):
curl -si "$SC_BASE/archetype" | head -1

# There is no DELETE route — retire-never-delete is structural:
curl -si -X DELETE "$SC_BASE/archetype/$MH_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" | head -1

# A published pattern referenced by an archetype can never be retired:
curl -si -X PATCH "$SC_BASE/fulfillmentPattern/$MH_BASE_PATTERN" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"lifecycleStatus": "retired"}' | head -2
```

**Expected:** `401` `Unauthorized`; `404` `NotFound` on `DELETE`; `409
StateConflict` naming `managed-hardware-service` on the pattern retirement —
the pattern stays `published` and no `FulfillmentPatternStateChangeEvent` is
published. Talking point: retire, never delete; reactivation of a retired
definition is `409`, content edits are audited and publish nothing, and only
create/retirement publish exactly one
`ArchetypeStateChangeEvent`/`ModifierStateChangeEvent`.

## Restore after the demo

Step 6 moved the seeded `managed-hardware-service` variant to the freshly
published pattern. Restore the seeded variant (the original construction
pattern is still published and unreserved):

```bash
curl -s -X PATCH "$SC_BASE/archetype/$MH_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d "{
    \"patternVariants\": [
      {\"condition\": [{\"modifier\": \"buildRequired\", \"value\": \"yes\"}],
       \"pattern\": {\"id\": \"$MH_VARIANT_PATTERN\"},
       \"ponrMilestone\": \"Construction complete\"}
    ]
  }" | jq '{code, patternVariants}'
```

The extra product specifications and the copied pattern version are harmless
draft/published data; leave them (definitions are never deleted) or retire the
created archetype if one was created for a variation of the demo.

## Talking points

- **TMF standards:** `archetype` and `modifier` are Galaxy extensions in
  TMF630 style under the existing TMF633 base (`id`/`href`/`@type`,
  `offset`/`limit` with `X-Total-Count`/`X-Result-Count`, `fields=`,
  `application/merge-patch+json`, the TMF `Error` schema on every failure,
  `Idempotency-Key` on create); the product specification declaration extends
  the TMF620 resource with `archetype`, `modifiers`, an `archetype` collection
  filter and `fields=` exposure. No published TMF API was changed.
- **Catalog-driven orchestration:** the archetype is the unit that
  standardizes fulfillment; a new archetype is data over a published pattern
  (plus modifiers and variants), not code. PONR is a configurable milestone
  per archetype and modifier — the pattern owns the boundary. New products
  need catalog data and patterns, not a deploy.
- **Sync + async on the edge:** the declaration validation and resolution are
  synchronous, fail-closed cross-catalog reads with the caller's forwarded
  token (no cache, no projection, no new identity). Registry creates and
  retirements publish `ArchetypeStateChangeEvent` / `ModifierStateChangeEvent`
  through the transactional outbox (same DSQL transaction) and the hub publish
  boundary; delivery is at-least-once, the sweeper republishes, consumers
  dedupe on `eventId`.
- **Governed by construction:** retire-never-delete (no DELETE route or
  statement), fail-closed Cedar `manageArchetypeRegistry`, a shared guard row
  serializing concurrent registry writes, and guards that refuse an edit or
  retirement invalidating an active declaration in any environment.
- **AI agents & live onboarding (not in this change):** no agent, MCP tool, UI
  or simulator is added; the reads and `archetypeResolution` are TMF630-shaped
  and authentication-only, so a later change can expose them through
  AgentCore Gateway without redesign. The pattern here is the same
  catalog/configuration-as-data approach the live-onboarding story uses for
  integrations: new behaviour through configuration, verified by contract.

## Links

- Change: `openspec/changes/archive/2026-12-28-add-archetype-registry/` (proposal › Demo story,
  design, tasks, `factory/threat-model.md`)
- ADRs: `docs/adr/0034-archetype-and-modifier-registry-service-catalog.md`,
  `docs/adr/0035-catalog-registry-validation-edges-forwarded-token.md`
- Runbook: `docs/runbooks/archetype-registry-operations.md`
- Component READMEs: `services/service-catalog/README.md` › Archetype and
  modifier registry; `services/product-catalog/README.md` › Archetype and
  modifier declaration
- Contracts: `contracts/openapi/service-catalog.yaml`,
  `contracts/openapi/product-catalog.yaml`,
  `contracts/asyncapi/service-catalog.yaml`
