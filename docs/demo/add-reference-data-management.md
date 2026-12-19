# Demo: add-reference-data-management — the vocabulary, governed

**The operations story:** the platform runs on an operational vocabulary —
vendors, access providers, reason codes, milestone and jeopardy codes. Until
now, adding a value meant a code release. Now an operations user adds a
reason code (`SITE_ACCESS_DENIED`) and a jeopardy code (`UNDERLAY_SLIP`)
through the API/Studio — **no code release, no ticket to engineering** — and
both are immediately readable by every consumer. The same user tries to
create a vendor named "Generic" and is **refused** with a TMF-shaped error
naming the reserved value (OM-CAT-19: no catch-all values), and a duplicate
code within a type is refused as a conflict. Retirement is final — a retired
entry leaves the active view instantly, stays readable for audit, and cannot
be reactivated. Each accepted create/retirement publishes exactly one
`ReferenceDataStateChangeEvent` through the transactional outbox.

The demo is a curl walkthrough against the deployed dev environment (~5
minutes). Every step below is one command with its expected result.

> **Status note (docs stage):** this script is written against the design's
> dev endpoints and the delivered API behaviour (contract + integration tests
> green — `factory/test-report.md`); it is exercised at the **deploy stage**
> (task 8.2's smoke runs the same matrix). Two pieces are **pending**: the
> Galaxy Studio reference-data screens (tasks 4.1/4.2 — `apps/studio` does not
> exist yet, so the walkthrough is API-level; the gated Playwright spec
> `tests/e2e/reference-data.spec.ts` covers the UI legs once Studio lands)
> and the additive Cedar policy `manageReferenceData` (task 5.1 — until it
> deploys, non-admin mutations 403 by implicit deny; the `galaxy-admin` user
> used here rides the delivered `adminFullAccess` blanket and works today).

## Setup (before the demo)

- Stacks deployed (`docs/runbooks/deploy-dev.md`): `Galaxy-dev-ProductCatalog`
  and `Galaxy-dev-ServiceCatalog` carry migrations `0008`–`0010` /
  `0022`–`0024` (the reference-data tables) — applied idempotently by the
  existing migration custom resources; **no new stack, API, Lambda, queue or
  secret anywhere**.
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`).
- Two access tokens (the pattern from the other runbooks):
  - `ADMIN_TOKEN` — the `galaxy-admin` user (mutations; an order-operations
    user works identically once task 5.1's policy lands);
  - `PM_TOKEN` — the `galaxy-pm` user (customer-project-manager) for the 403
    leg.
- **No seed data needed** — the demo *is* the seed: every entry is created
  live through the API (the design's Test design hooks: `SITE_ACCESS_DENIED`
  reason code, `UNDERLAY_SLIP` jeopardy code). Re-runs are safe: a duplicate
  create returns the 409 shown in step 4 (or replay the same
  `Idempotency-Key` to get the original 201).

Shell shorthand:

```bash
PC_URL=<Galaxy-dev-ProductCatalog ApiEndpoint output>
SC_URL=<Galaxy-dev-ServiceCatalog ApiEndpoint output>
PC_BASE="$PC_URL/tmf-api/productCatalogManagement/v5"
SC_BASE="$SC_URL/tmf-api/serviceCatalogManagement/v5"
```

## Steps and expected results

### 1. Operations adds a reason code — no code release (1:00)

```bash
curl -si -X POST "$PC_BASE/referenceData" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-reason-1" \
  -d '{
    "type": "reasonCode",
    "code": "SITE_ACCESS_DENIED",
    "name": "Site access denied",
    "description": "Guard could not access the site premises.",
    "attributes": {"category": "installation"}
  }' | head -6
```

**Expected:** `201` + `Location: …/referenceData/<uuid>`; the body carries
`id`, `href`, `@type: "ReferenceData"`, `type`, `code`, `name`, `status:
"active"`, `attributes`, `createdAt`. Then read it back with a *different*
caller's token (any authenticated user — reads are auth-only):

```bash
curl -s "$PC_BASE/referenceData?type=reasonCode&status=active" \
  -H "Authorization: Bearer $PM_TOKEN" | jq '.[] | {code, name, status}'
```

**Expected:** `SITE_ACCESS_DENIED` appears immediately — there is no cache
anywhere in the write-to-visible path (no read cache, no projection, no
deploy). Talking point: the fixed type set (`vendor`, `accessProvider`,
`reasonCode`) is code; the **values** are pure data — that is the
catalog-driven philosophy applied to operational vocabulary.

### 2. The other component's vocabulary (0:30)

```bash
curl -s -X POST "$SC_BASE/referenceData" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-jeopardy-1" \
  -d '{
    "type": "jeopardyCode",
    "code": "UNDERLAY_SLIP",
    "name": "Underlay network slip"
  }' | jq '{code, type, status}'

# A cross-component type is refused — reasonCode belongs to product-catalog:
curl -si -X POST "$SC_BASE/referenceData" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-cross-1" \
  -d '{"type": "reasonCode", "code": "X1", "name": "X"}' | head -1
```

**Expected:** `UNDERLAY_SLIP` → `201` with `status: "active"` (the
service-catalog types are `milestoneCode` / `jeopardyCode`). The
cross-component create → `400` naming `reasonCode` — each component owns its
fixed type set; the registry is one TMF630-style family per component
(ADR-0021), not one shared service.

### 3. The catch-all rejection — OM-CAT-19 (0:45)

```bash
curl -si -X POST "$PC_BASE/referenceData" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-generic-1" \
  -d '{"type": "vendor", "code": "VENDOR-1", "name": "Generic"}' | head -1

# Case does not help — and neither does unicode trickery:
curl -si -X POST "$PC_BASE/referenceData" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-generic-2" \
  -d '{"type": "vendor", "code": "GENERIC", "name": "Fallback vendor"}' | head -1
```

**Expected:** both → `400` `InvalidInput`, the message **naming the
offending value** ("Reserved catch-all value 'Generic' is not permitted for
name" / for `code`). Nothing is stored — the collection count is unchanged —
and **no event** is published. The check is the shared `py-common` validator:
case-insensitive after NFKC normalization, zero-width/control-character
stripping and trim, so `GENERIC`, `Ｕｎｋｎｏｗｎ`, `Gen\u200beric` and
`" Generic "` are all caught. Talking point: the reserved list is
**governance config, not ops vocabulary** — tuning it is an env change
(`GALAXY_REFERENCE_DATA_RESERVED_TOKENS`), never an API the registry could
edit about itself (ADR-0021 decision 3).

### 4. Duplicate code is a conflict (0:30)

```bash
curl -si -X POST "$PC_BASE/referenceData" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-dup-1" \
  -d '{"type": "reasonCode", "code": "SITE_ACCESS_DENIED", "name": "Copy"}' | head -1
```

**Expected:** `409` `StateConflict` naming the existing entry — `UNIQUE
(type, code)` is the race-safe arbiter (SQLSTATE `23505` → reload → 409), so
two concurrent creates produce exactly one entry. The same `code` under a
**different** type is accepted (the unique pair, not the code alone, is
guarded), and matching is case-sensitive (`ACME` ≠ `acme`).

### 5. Retire — final, instant, still readable (1:00)

```bash
ENTRY_ID=<uuid from step 1>

# Retire:
curl -si -X PATCH "$PC_BASE/referenceData/$ENTRY_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"status": "retired"}' | head -3

# Excluded from the active view, immediately:
curl -s "$PC_BASE/referenceData?type=reasonCode&status=active" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq '[.[] | .code]'

# …but still readable, with its status exposed:
curl -s "$PC_BASE/referenceData/$ENTRY_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq '{code, status}'

# Reactivation is refused:
curl -si -X PATCH "$PC_BASE/referenceData/$ENTRY_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"status": "active"}' | head -1
```

**Expected:** retire → `200` (`status: "retired"`); the `status=active`
filter no longer returns it; the unfiltered read still returns it (history is
a feature — audit and fallout traceability); reactivation → `409`
`StateConflict` ("Retired reference data entries cannot be reactivated;
retirement is final"), state unchanged, no event. Talking point:
**retire-never-delete is structural** — no DELETE route exists in the
contract or the router at all (a source-grep test pins it), and the retired
code can never be reused.

### 6. Events — exactly one per accepted change (0:45)

Every accepted create (steps 1–2) and retirement (step 5) published exactly
one `galaxy.product-catalog.ReferenceDataStateChangeEvent` /
`galaxy.service-catalog.ReferenceDataStateChangeEvent`: the outbox row is
written **in the same DSQL transaction** as the change, published after
commit through the hub publish boundary (ADR-0001), and the registered hub
outbox sweeper republishes anything unpublished past 60 s — at-least-once,
consumers dedupe on `data.eventId`. The deploy smoke (task 8.2) verifies
delivery to a registered hub listener verbatim; the envelope carries
`subject` = entry id, the `correlationid` extension and **no `orderid`**
(not order-scoped), payload
`data.event.referenceData = {id, type, code, name, status}`.

Nothing was published for any rejection (steps 3–4) or for content-only
edits — zero events on every 400/403/409/503 path.

### 7. The refusals — auth and role gating (0:30)

```bash
# No token → TMF 401 (every route, read and write alike):
curl -si "$PC_BASE/referenceData" | head -1

# A caller without the role → 403 on a mutation:
curl -si -X POST "$PC_BASE/referenceData" \
  -H "Authorization: Bearer $PM_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-deny-1" \
  -d '{"type": "vendor", "code": "VENDOR-PM", "name": "PM vendor"}' | head -1

# …while the same caller CAN read (reads are auth-only):
curl -si "$PC_BASE/referenceData" -H "Authorization: Bearer $PM_TOKEN" | head -1
```

**Expected:** `401` `Unauthorized` (TMF `Error` body) without a token; `403`
`Forbidden` (+ `denied` audit entry) for the PM on the mutation — nothing
changed, no event; `200` for the PM's read. Mutations are one fail-closed
Cedar decision (`manageReferenceData`; `order-operations` + admin) **before
any work**; a Verified Permissions outage degrades mutations to `503`
(fail closed, never a silent allow) while reads stay available.

## Talking points

- **TMF standards:** the registry is a Galaxy extension in TMF630 style under
  the existing TMF620/TMF633 API bases — `id`/`href`/`@type`, `offset`/`limit`
  with `X-Total-Count`/`X-Result-Count`, `fields=` selection,
  `application/merge-patch+json`, the TMF `Error` schema on every failure,
  `Idempotency-Key` on create. No published TMF API changed.
- **Catalog-driven, no code release:** new products need catalog data and
  patterns, not code — and now the operational vocabulary (reason, jeopardy,
  milestone, vendor, access-provider codes) is governed data too. The type
  set is fixed in code by design; the values are data, maintained by
  operations alone.
- **Governed by construction:** no catch-all values (OM-CAT-19) via one
  shared unicode-hardened validator; `(type, code)` uniqueness race-safe by
  constraint; retire-never-delete structural; every mutation fail-closed
  Cedar-gated; creation idempotent.
- **Sync + async on the edge:** the sync REST command path, and the async
  event path (transactional outbox → hub boundary → bus → registered
  listeners) with sweeper recovery — the same layered retry ownership as
  every other component (AGENTS.md §2.4).
- **The seam for what's next:** roadmap #6 (capability routing by vendor) and
  #14 (jeopardy reporting / KPI codes) consume the `(type, code, status)`
  contract and these events — the registry is built for them; point-of-use
  enforcement is deliberately a separate change.