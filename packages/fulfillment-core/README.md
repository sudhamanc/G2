# galaxy-fulfillment-core

The shared fulfillment-simulator engine (`add-fulfillment-simulators`). The
**Cosmos** (`simulators/cosmos`) and **OSO** (`simulators/oso`) fulfillment
simulators are thin shells over this library: each shell contributes one
validated `VendorProfile` (resource names, paths, status vocabulary, seeded
work types) and nothing else. One engine, two voices — the conformance suite
(`tests/conformance.py::run_conformance`) runs the same ~42 behavioral tests
against **both** profiles, so a shell that diverges fails.

The package ships under `packages/` (not `simulators/`) because the delivered
Lambda bundler (`GalaxyPythonFunction` → `UvLocalBundling` →
`findWorkspaceLibrarySrcs`) copies only workspace library sources under
`packages/*/src` into the asset (design §4). Both simulator `pyproject.toml`s
declare `galaxy-fulfillment-core = { path = "../../packages/fulfillment-core" }`.

- Package: `galaxy-fulfillment-core` · import name: `fulfillment_core`
- Spec: `openspec/specs/simulators/` (delta: `openspec/changes/archive/2026-12-23-add-fulfillment-simulators/specs/simulators/spec.md`)
- Contracts: `contracts/openapi/simulators/cosmos.yaml`, `contracts/openapi/simulators/oso.yaml`
- Design: `openspec/changes/archive/2026-12-23-add-fulfillment-simulators/design.md` (§3 scenarios, §4 profile, §5 delivery, §6 materialization, §8 config bounds, §17 errors)

## Modules

| Module | Responsibility |
|---|---|
| `profile.py` | The `VendorProfile` dataclass — everything that differs between the two voices; validated at import (every progression starts `pending`, ends terminal, stays inside the vocabulary) |
| `models.py` | Closed Pydantic v2 boundary models (request/response bodies, records, config, vendor + TMF errors), pinned to the contracts |
| `store.py` | DynamoDB single-table access: item builders (PK/SK), GSI1 `records-by-time` / GSI2 `callbacks-due` queries, the accept transaction, conditional guards, reset deletes |
| `accept.py` | The accept pipeline in the pinned gate order (below) |
| `plan.py` | Outcome-plan computation at accept (transitions, `finalOutcome`, `outcomeError`, `terminalAt`, `callbackDueAt`) |
| `materialize.py` | The pure status materialization function — the single implementation the status read, the listing, the delivery and the record read all call (they always agree) |
| `scenario.py` | The six scenario scripts + the gate resolution + the `failureRate` overlay |
| `rng.py` | The `frac(*parts)` sha256 derivation — the only randomness in the engine |
| `callback.py` | Delivery: config-live `callbackUrl`, send-time url_guard, body assembly, signing, conditional mark, attempt bounds, suppression, the M-1 early-callback re-check |
| `signing.py` | The HMAC canonical string — `X-Galaxy-Signature` = HMAC-SHA256 over `"<epochSeconds>.<rawBody>"` (epoch seconds, never ISO — the hub receiver parses `int()`) |
| `dispatch.py` | The dispatcher's two entry shapes: SQS batch events (`{workId}` messages) and the Scheduler backstop scan (empty payload) — one idempotent delivery path |
| `config.py` | Config validation bounds, merge update (all-or-nothing), URL guard at write time, `_ddb_safe_rate` underflow normalization |
| `history.py` | Record writes/updates, paginated collection, `fields=` projection with the required-field identity keys |
| `url_guard.py` | The delivered CPQ/NRM url_guard pattern (https-only; private/loopback/link-local/metadata/ULA rejected; DNS fail-closed; no redirects) — one shared copy |
| `router.py` | `build_router(profile)` — the API-Gateway proxy handler: vendor routes + `/_sim/<sys>` control routes with the handler-side Cognito JWT + `admin` gate |
| `errors.py` | Vendor/TMF error mapping (§17) |
| `seed_data.py` | The seeded default config (identical for both simulators) |
| `deps.py` | Shared dependency helpers |

## Work-order acceptance — the pinned 9-step gate order

`accept.py` implements the gate order exactly (tasks must keep it; the code
review verified it):

1. `X-Api-Key` verify (the router's job) → vendor `401`, **no record, no state**.
2. Parse + closed-schema validation → vendor `400` naming the field, **no work
   item created**; a `rejected` record is written.
3. `workType` lookup in the seeded `WORKTYPE#` catalog → unknown: vendor `400`
   naming `workType`. `relatedWorkRef` (when present) must resolve (same
   `orderItemRef` via `WORKIDX#`, or an existing work) → unknown: vendor `400`
   naming `relatedWorkRef`. Terminate/amend referencing an order item with no
   prior work are still **accepted** (PONR/validity is orchestration behavior).
4. Increment `callCounter`; evaluate the `failureRate` overlay → 503
   `TEMPORARILY_UNAVAILABLE` (retryable; the key is **not** consumed).
5. Scenario gate: `fail-first-succeeds-on-retry` ⇒ the `FAILSEEN#` rule (first
   sighting of a key answers 503; the same-key retry is accepted).
6. Compute the deterministic outcome plan under the **current** config
   (scenario/seed/delay captured at accept — mid-run switches affect
   subsequent accepts only).
7. `TransactWriteItems` — work, record, index, idempotency (`IDEM#`), counter
   in one conditional transaction (one winner per key; the concurrent loser
   replays the stored original).
8. Fast-lane enqueue when `0 < callbackDueAt - now ≤ 900 s` (enqueue failure
   is absorbed — the backstop is the guarantee).
9. `timeout` scenario ⇒ hold `timeoutHoldMs` (the work is persisted **first** —
   history survives the gateway 504; the same-key retry hits `IDEM#` and
   returns the original with **no hold**); then answer **201** with the work
   (or the `IDEM#` replay of it).

The `IDEM#` replay check sits **before** the counter increment: a replay never
re-draws the failure-rate overlay or consumes a second hold. Failed accepts
never consume the key (no `IDEM#` write on any rejection path).

## Work-resource projection and `fields=` identity keys

`history.py::project_fields` enforces the TEST-CPQ-1 convention: each
resource's `*_REQUIRED_FIELDS` tuples match the contracts' `required` lists
exactly (verified against both YAMLs programmatically), so a `fields=`
selection **never drops a required field** (e.g. `fields=status` still returns
`id`, `kind`, `workRef`, `orderItemRef`, `siteRef`, `scenario`,
`idempotencyKey`, `createdAt`, `updatedAt`). An **all-whitespace** `fields=`
value is treated as absent (the full item), not an empty projection
(TEST-FS-4). Unknown attributes are rejected with a TMF `400`.

## The dispatcher — two lanes, one delivery path (ADR-0021)

One dispatcher function per simulator, two triggers, one idempotent delivery
path (`dispatch.py` → `callback.py`):

- **Fast lane** — at accept, when `0 < callbackDueAt - now ≤ 900 s` (the SQS
  `DelaySeconds` ceiling is the service limit), the accept invocation sends
  `{workId}` to the simulator's callback queue with the remaining delay.
  Beyond 900 s: no message — the backstop owns it.
- **Backstop lane** — an EventBridge Scheduler rule `rate(1 minute)` invokes
  the dispatcher with an empty payload → scan mode: every due-and-undelivered
  work of **any** delay size (GSI2 `CALLBACKS`), including enqueue losses and
  redelivery exhaustion.

The delivery path (`callback.py::_deliver`), in order:

1. **Dedupe guard** — `callbackState != scheduled` → no-op (already settled).
2. **M-1 early-callback re-check** — the dispatcher re-checks
   `now >= callbackDueAtMs` and materializes a **terminal** status before
   POSTing. An early-surfacing fast-lane message (queue injection, visibility
   anomaly, SQS delay violation) performs **no POST** and leaves the work
   `scheduled`; a non-terminal materialized status fails closed. Proven at
   three test levels (unit `test_m1_early_message_performs_no_post`,
   conformance `m1_early_message_no_post` on both shells, security suite
   `test_e1`/`test_e2` through the dispatcher's SQS entry shape).
3. **Config-live `callbackUrl`** — read at **delivery** time (a mid-run repoint
   applies to every undelivered callback); `null` → mark `suppressed` (the
   work still completes via polling; a later repoint does **not** resurrect
   suppressed callbacks).
4. **Send-time url_guard** — fail closed: guard failure aborts the send, is
   logged, and leaves the work `scheduled` for the next tick.
5. **Materialize + sign + POST** — the body is the vendor work resource
   verbatim (`workOrderId`/`provisioningJobId` at the root — the hub's
   `externalRefPath`; `correlationId` echoed; `error` present on failures).
   `X-Galaxy-Signature` = HMAC-SHA256 over `"<epochSeconds>.<rawBody>"`; the
   secret is read at delivery time from the registry callback-hmac secret
   (env ARN only), never logged/cached/returned. No redirects; 10 s timeout.
6. **Classify** — 2xx → conditional mark `delivered`; 4xx → permanent
   `failed` with `lastOutcome`; 5xx/timeout/network → `attempts + 1`, state
   stays `scheduled` (the next backstop tick retries); after
   `SIM_MAX_DELIVERY_ATTEMPTS` (5) → `failed`.

The **conditional delivery mark** (`callbackState = :scheduled` condition) is
the single writer of the terminal delivery state: fast-lane/backstop overlap
may POST twice before either marks — the hub receiver's delivered idempotency
makes the duplicate a `200 no-op`, and the hub's `systemId#externalRef`
correlation resolves the durable wait **exactly once**. The dispatcher never
raises on delivery failure (it records), so the DLQ is a defect channel, not a
retry channel — retry ownership stays single-layered.

## Determinism replay under `demo-seed-1`

Determinism is **by construction**, not by testing alone:

- One randomness primitive: `frac(*parts) = int(sha256("|".join(...)).hexdigest()[:16], 16) / 16**16`
  (`rng.py`) — deterministic across processes and runs; **no `random` module
  anywhere** (grep-pinned by a test).
- **Deterministic ids**: `workId = <wo-|pj-> + sha256(seed | orderItemRef |
  siteRef | workType | idempotencyKey)[:12]` — distinct keys ⇒ distinct work;
  same key + same refs ⇒ same id; seeded replays are id-identical. Rejection
  records carry `rej-` + a deterministic hash; cancellation records carry
  `<workOrderId>#cancel`.
- **Fixed seeded step durations** — the full progression completes in ~9–13 s
  with no jitter.
- The determinism assertion compares **recorded fields** (work ids, per-site
  `finalOutcome` map, materialized statuses, delivery results, record set) at
  a pinned clock — never elapsed time.

`tests/test_determinism_replay.py` runs reset → run → reset → run for **all
six scenarios** under seed `demo-seed-1`, plus a cross-process replay check.
The pinned `demo-seed-1` expectations:

- **`partial-failure`** (threshold 0.5, site-keyed draw): `site-a` 0.9856 ⇒
  **completed**, `site-b` 0.8288 ⇒ **completed**, `site-c` 0.0371 ⇒ **failed**
  — a deterministic mixed fan-out for the three demo sites.
- **`failureRate` overlay** (rate 50, call-counter-keyed): counters 1–6 ⇒
  reject, pass, reject, pass, pass, reject. A rejected call never poisons its
  idempotency key (the draw keys on the call counter, not the key).

## The six scenarios

| Scenario | Behavior |
|---|---|
| `happy-path` | Accept computes the full progression; `finalOutcome = completed`; callback after `callbackDelayMs` (default 500 ms) |
| `partial-failure` | Per-site outcome from the seeded draw keyed `(seed, scenario, "partial", siteRef)` vs `partialFailureThreshold` (0.5); failed sites get `FULFILLMENT_FAILED`/`PROVISIONING_FAILED` + a signed failure callback |
| `timeout` | Persists the work **first**, then holds the response `timeoutHoldMs` (default 20 000 ms, bounded ≤ 25 000); the caller's read timeout fires first; the same-key retry returns the original (no hold on the replay path) |
| `late-callback` | The happy-path plan with an operator-configured `callbackDelayMs` beyond the platform's callback wait (unbounded); ≤ 900 s rides the fast lane, beyond it only the backstop; polling completes the work in the meantime |
| `rejection-after-accept` | **Every** accepted work fails in flight at `lastIntermediateAt + failAfterOffsetMs` (2000) with a vendor error + a signed failure callback — the deliberate failure Act 3 recovers from with pre-PONR saga compensation |
| `fail-first-succeeds-on-retry` | First request for a key answers 503 `TEMPORARILY_UNAVAILABLE` (key not consumed); the same-key retry is accepted and the work completes |

The `failureRate` overlay applies to **call outcomes** in all scenarios (it
never alters `rejection-after-accept`'s deterministic failure) and does not
fire inside the `timeout` hold path.

## Config bounds (`PUT /_sim/<sys>/config`)

Merge semantics: every field optional; the **provided** fields are applied,
the omitted ones keep their current values. All provided fields are validated
first (bounds + URL guard), then a single atomic `UpdateItem` applies exactly
the validated set — an invalid body is a TMF `400` and the **previous
configuration remains in effect** in its entirety. The body is closed: an
unknown key — including the read-only counters — is a `400`.

| Field | Bound | Notes |
|---|---|---|
| `scenario` | enum of the six | |
| `seed` | string, 1–64 chars | same seed + scenario ⇒ same pattern |
| `latencyMs` | integer 0–25 000 | bounded under the API Gateway HTTP API's 29 s integration limit |
| `failureRate` | number 0–100 | percent; the overlay; sub-1e-128 values normalized to `0.0` (TEST-FS-5 — DynamoDB serializer `Emin=-128`) |
| `callbackDelayMs` | integer ≥ 0, **no upper bound** | ADR-0021 — unbounded delays are the requirement |
| `callbackUrl` | `[string, null]`, uri | url-guarded at write **and** every send; `null` clears (callbacks then held `suppressed` at delivery) |
| `timeoutHoldMs` | integer 0–25 000 | the `timeout` scenario's hold |
| `workCounter`, `callCounter` | read-only | absent from the update schema (closed body → `400` if sent) |

Config read timing: `scenario`, `seed`, `latencyMs`, `failureRate`,
`timeoutHoldMs` and `callbackDelayMs` are read at **accept** and baked into
the work's plan; `callbackUrl` is read at **delivery** time.

## Error model

**Vendor surface** (data API) — `{error: {code, reason}}`, never TMF-shaped:

| Code | HTTP | Meaning |
|---|---|---|
| `INVALID_REQUEST` | 400 | validation (missing/unknown field, named in `reason`) — non-retryable; no work created |
| `UNAUTHORIZED` | 401 | missing/wrong `X-Api-Key` — non-retryable |
| `NOT_FOUND` | 404 | unknown work reference — non-retryable |
| `STATE_CONFLICT` | 409 | cancellation of settled work (names the current state) — non-retryable; outcome unchanged |
| `TEMPORARILY_UNAVAILABLE` | 503 | fail-first first sighting / failure-rate overlay — retryable; key not consumed |
| `FULFILLMENT_FAILED` (Cosmos) / `PROVISIONING_FAILED` (OSO) | — | **not an API response** — the in-flight failure carried on the work resource (`error`), delivered by the failure callback and the pollable status |

**Control surface** — the TMF `Error` schema: `400 InvalidInput`,
`401 Unauthorized`, `403 Forbidden`, `404 NotFound`, `500 InternalError`.
`409` is unused on the control plane.

## Running and testing locally

```bash
# unit + conformance-infra tests (moto-backed)
uv run pytest packages/fulfillment-core/tests

# determinism replay suite
uv run pytest packages/fulfillment-core/tests/test_determinism_replay.py

# lint / format / types
uv run ruff check packages/fulfillment-core
uv run ruff format --check packages/fulfillment-core
uv run mypy --strict packages/fulfillment-core/src
```

The conformance suite is invoked from each shell
(`simulators/cosmos/tests/test_conformance.py`, `simulators/oso/tests/test_conformance.py`)
— run the shell suites to exercise both voices:

```bash
uv run pytest simulators/cosmos/tests simulators/oso/tests
```

Coverage at delivery: `fulfillment_core` 92% lines (threshold 80%).

## Forward obligations

- The hub must **adopt, not duplicate**, the registry-namespace callback
  secrets (`galaxy/dev/integration-hub/registry/<sys>/callback-hmac`) — the
  simulator stacks create them until the hub takes namespace ownership
  (TM-IS-01 / NRM precedent).
- The registry system ids `cosmos` / `oso` are **assumed** — change 9
  (`wire-walking-skeleton-demo`) owns registration and coordinates; if the
  ids differ, only the hub-managed secret paths and the registry entry change
  (configuration, no simulator change).
- Both contracts are kept strictly conformant so they double as future MCP
  tool schemas; a future integration-onboarding agent would drive the control
  API (`/_sim/<sys>/config`, `/scenarios`, `/seed`, `/reset`) for live-
  onboarding demo scenario setup.
