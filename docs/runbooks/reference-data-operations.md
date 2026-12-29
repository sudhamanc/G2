# Runbook: reference-data operations

Operates the operational reference-data registry delivered by
`add-reference-data-management`: the `referenceData` resource family in the
two catalog components —

- **product-catalog** (`/tmf-api/productCatalogManagement/v5/referenceData`):
  types `vendor`, `accessProvider`, `reasonCode`;
- **service-catalog** (`/tmf-api/serviceCatalogManagement/v5/referenceData`):
  types `milestoneCode`, `jeopardyCode`.

Operations (order-operations role, or admin) creates, edits and retires the
vocabulary the platform runs on — **no code release, no ticket to
engineering**. Entries take effect for every reader immediately (there is no
cache anywhere in the write-to-visible path). Reads are open to any
authenticated caller.

The same flows apply to both components; commands below use product-catalog
(`PC_BASE`) and note the service-catalog equivalents (`SC_BASE`).

> **Status note:** the additive Cedar policy `manageReferenceData`
> (change task 5.1) is pending. Until it deploys, **non-admin mutations fail
> closed with 403** (Cedar implicit deny) — safe by construction. The `admin`
> user rides the delivered `adminFullAccess` blanket and can mutate today.
> Reads work for every authenticated caller regardless.

## 0. Prerequisites

- Stacks deployed (`docs/runbooks/deploy-dev.md`): `Galaxy-dev-ProductCatalog`
  and `Galaxy-dev-ServiceCatalog` carry migrations `0008`–`0010` /
  `0022`–`0024` (the reference-data tables + their async indexes), applied
  idempotently by the existing migration custom resources.
- Endpoints and tokens (same pattern as the other runbooks):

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
  # An order-operations user works identically once task 5.1's policy lands.
  # PM_TOKEN (galaxy-pm, customer-project-manager) is the 403 leg below.
  ```

## 1. Read the registry

```bash
# Everything (newest first), paginated:
curl -s "$PC_BASE/referenceData?offset=0&limit=50" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq '.[] | {type, code, name, status}'

# Filter by type and/or status (exact match, AND-combined):
curl -s "$PC_BASE/referenceData?type=reasonCode&status=active" \
  -H "Authorization: Bearer $ADMIN_TOKEN"

# Attribute selection (top-level allow-list; unknown attribute → 400):
curl -s "$PC_BASE/referenceData?fields=id,code,name,status" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

`X-Total-Count` is the **filtered** total and `X-Result-Count` the page size
(TMF630 headers — inspect with `curl -si … | grep -i x-`). A retired entry
stays in the unfiltered collection with `status: "retired"`; the
`status=active` filter excludes it immediately.

## 2. Create an entry

`Idempotency-Key` is **required** on create (a replay with the same key
returns the original status and entry id; a failed command does not consume
its key).

```bash
curl -si -X POST "$PC_BASE/referenceData" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: rd-$(date +%s)" \
  -d '{
    "type": "reasonCode",
    "code": "SITE_ACCESS_DENIED",
    "name": "Site access denied",
    "description": "Guard could not access the site premises.",
    "attributes": {"category": "installation"}
  }' | head -5
```

**Expected:** `201` + `Location: …/referenceData/<uuid>`; the body carries
`id`, `href`, `@type: "ReferenceData"`, `type`, `code`, `name`, `status:
"active"`, `attributes`, `createdAt`. The entry is readable by every
authenticated caller immediately. Exactly one
`galaxy.product-catalog.ReferenceDataStateChangeEvent` was published (see
§7).

Validation (all → TMF `400` naming the offender, nothing stored, no event):

| Input | Rejection |
|---|---|
| `type` unknown or missing (or another component's type) | 400 `InvalidInput` |
| `code`/`name` a reserved catch-all token (§6) | 400 `InvalidInput` |
| `code` outside `^[A-Za-z0-9._-]{1,128}$`; empty/oversized `code` (≤128) / `name` (≤256) / `description` (≤2000); serialized `attributes` > 16 KB | 400 `InvalidInput` |
| any key outside `{type, code, name, description, attributes}` — including `status`, `id`, `href`, timestamps | 400 `InvalidInput` naming the key |
| no `Idempotency-Key` | 400 `MissingIdempotencyKey` |

A duplicate `(type, code)` — irrespective of status, so a retired code can
never be reused — is a **409 `StateConflict`** naming the existing entry. The
same `code` under a **different** type is accepted (the unique pair, not the
code alone, is guarded; `ACME` and `acme` are distinct codes — matching is
case-sensitive).

## 3. Edit an entry (content only)

`PATCH` with `application/merge-patch+json`; allow-list
`{name, description, attributes, status}`. `type` and `code` are immutable
(any patch carrying them → 400 in **every** state). `null` values → 400.

```bash
ENTRY_ID=<uuid from step 2>
curl -s -X PATCH "$PC_BASE/referenceData/$ENTRY_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"description": "Updated wording."}'
```

**Expected:** `200` with the updated entry. Content edits publish **no
event** (events are tied to create and retirement only). A new `name` that is
a reserved catch-all token → 400 (§6).

## 4. Retire an entry

```bash
curl -si -X PATCH "$PC_BASE/referenceData/$ENTRY_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"status": "retired"}' | head -3
```

**Expected:** `200`, the entry now reads `status: "retired"` and stays
readable; exactly one `ReferenceDataStateChangeEvent` (status `retired`) is
published. The retirement is a guarded conditional update
(`WHERE status = 'active'` + outbox row in the same transaction), so a
concurrent retire is effect-free — re-applying `{"status": "retired"}` to an
already-retired entry is a `200` **no-op with no second event** (likewise
`{"status": "active"}` on an active entry).

## 5. Why reactivation is 409 — and deletion never happens

- `PATCH {"status": "active"}` on a retired entry → **409 `StateConflict`**
  ("Retired reference data entries cannot be reactivated; retirement is
  final"), state unchanged, no event. Retirement is the only deactivation:
  history stays readable for audit and fallout traceability, and consumers
  enforce active-only references at the point of use.
- **There is no DELETE route in the contract or the router at all** —
  retire-never-delete is structural (ADR-0021 decision 2), not a convention:
  no DELETE statement exists in either module (a source-grep test pins it),
  and any other method on `/referenceData[/{id}]` answers the TMF 404.
- Consequence to plan for: retired rows accumulate and a retired `(type,
  code)` can never be reused. At registry scale (hundreds of entries) this is
  negligible; if a code must be "replaced", create a new code and retire the
  old one.

## 6. Catch-all rejection (OM-CAT-19) and tuning the reserved list

A `code` or `name` matching a reserved catch-all token is rejected with a TMF
`400` naming the offending value — nothing stored, no event. The default list
(casefolded): `generic, unknown, n/a, none, other, misc, tbd, various,
multiple, all, default`.

The check is the shared `py-common` validator
(`galaxy_common.reference_data`), **case-insensitive** after normalization —
NFKC, Cc/Cf-character stripping (zero-width spaces, bidi controls, soft
hyphen), whitespace trim, casefold. So `GENERIC`, `Ｕｎｋｎｏｗｎ` (fullwidth),
a zero-width-space-injected `Gen\u200beric` and `" Generic "` (padded) are all
caught. The normalization is comparison-only — stored values are never
rewritten, so the case-sensitive `UNIQUE (type, code)` is unaffected.
Enforced at create (`code` then `name`) and at patch (the new `name` only).

**Tuning the list is a config change, never a code release** — and it is
deliberately **not** API-maintainable (operations editing the rule through the
registry the rule governs would be circular; ADR-0021 decision 3):

```bash
# Set the override on BOTH router Lambdas (comma-separated; each token is
# normalized on read — case and padding do not matter). Read the current env,
# add the variable, write it back:
FN=<product-catalog router Lambda name>   # and again for service-catalog
aws lambda get-function-configuration --function-name "$FN" \
  --query 'Environment.Variables' --output json > /tmp/rd-env.json
# edit /tmp/rd-env.json: add
#   "GALAXY_REFERENCE_DATA_RESERVED_TOKENS": "TBA,placeholder"
aws lambda update-function-configuration --function-name "$FN" \
  --environment file:///tmp/rd-env.json \
  --profile aws-toolkit --region us-east-2
```

The variable is read on **every validation call**, so the new list applies
from the next request — no restart, no redeploy. Unset/empty/all-malformed
input falls back to the default constant; malformed entries (empty after
trim) are ignored, never fatal.

> **Caveat:** the stack does not manage this variable, so a CDK redeploy
> drops it. For a **permanent** tuning, land it as an OpenSpec change that
> adds the env to the catalog stacks (or change the `py-common` constant).

## 7. Troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| `401` on any route (read or write) | missing/invalid/expired token, wrong audience | Re-authenticate; check `GALAXY_AUTH_AUDIENCE` on the router Lambda matches the client ids (the CR-01 class) |
| `403` on a mutation | caller lacks `order-operations`/`admin` (or task 5.1's policy has not deployed yet — implicit deny) | Check the caller's `cognito:groups`; confirm the additive `manageReferenceData` policy deployed with the catalog stacks |
| `503 PolicyServiceUnavailable` on a mutation | Verified Permissions error/timeout — **fail closed, never a silent allow** (+ `failed` audit entry) | Transient: retry. Sustained: check VP health; reads stay available meanwhile |
| `404` on `/referenceData/{id}` | unknown **or malformed (non-UUID)** id — no information leak | Verify the id from the collection or the create's `Location` |
| `409 StateConflict` on create | duplicate `(type, code)` (irrespective of status) | The message names the existing entry; edit or retire it, or pick a new code |
| `409 StateConflict` on patch | reactivation of a retired entry | By design (§5) — create a new entry instead |
| `400` naming a value | catch-all rejection, unknown type, bound/charset violation, unknown key | The message names the offender; see §2/§6 |
| An event did not arrive | hub publish failure is **never** surfaced (the change already committed) | The registered outbox sweeper republishes rows unpublished past 60 s — at-least-once; consumers dedupe on `data.eventId` (== envelope `id`). Check the component's `PublishFailures` metric; no manual redrive is needed for the outbox path |
| `503 ServiceUnavailable` | DSQL OCC retries exhausted / connection failure | Retry — the command is idempotent under its `Idempotency-Key` |

Event invariants (both components): exactly **one**
`ReferenceDataStateChangeEvent` per accepted create/retirement, **zero** on
every rejection path (400/403/409/503) and for content-only patches.
Envelope: `type = galaxy.<component>.ReferenceDataStateChangeEvent`,
`source = urn:galaxy:<component>`, `subject` = entry id, `correlationid`
extension, **no `orderid`** (not order-scoped); payload
`data.event.referenceData = {id, type, code, name, status}`.

## 8. Verify after a deploy

The deploy smoke (change task 8.2) runs the full matrix verbatim: 401
unauthenticated; 403 for a non-permitted role; 201 + `Location` for an
authorized create; 400 naming `Generic` with nothing stored; 409 duplicate;
retire → 200 → readable `retired` + excluded from the `status=active`
filter; 409 reactivation; idempotency replay; exactly one event per
create/retirement delivered to a registered listener; nothing published for
rejections; a system client denied on a mutation. The demo script
[`docs/demo/add-reference-data-management.md`](../demo/add-reference-data-management.md)
walks the same surface.

## Links

- Change: `openspec/changes/archive/2026-12-28-add-reference-data-management/` (proposal, design
  › Error model / › Configuration, tasks, `factory/threat-model.md`)
- ADR: `docs/adr/0021-reference-data-registry-per-component-tmf630.md`
- Component READMEs: `services/product-catalog/README.md` › Reference-data
  registry; `services/service-catalog/README.md` › Reference-data registry
- Shared validator: `packages/py-common/README.md` › reference_data
- Deploy/teardown: `docs/runbooks/deploy-dev.md`