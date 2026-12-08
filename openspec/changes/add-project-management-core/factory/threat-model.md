# Threat Model — add-project-management-core (LEAN pre-build sketch)

> **FAST-TRACK note:** this is a lean 1-page sketch of the threats and mitigations the
> build must internalize, produced before build. The **full STRIDE threat model and the
> security code review are deferred to post-build (before archive)**, per the factory
> fast-track decision. This sketch is the baseline the post-build review checks against.

Inputs: `design.md` (D1–D11, §5 scoping, §7 security), `proposal.md`, spec delta,
delivered party-account / identity-access / event-hub patterns (ICA-09/ICA-12, AR-1,
ADR-0015, ADR-0003/0004).

## Assets

| Asset | Class | Where |
|---|---|---|
| Project / site / milestone / order-link data | internal | `project_*` DSQL tables |
| RAID item + task content (owner, descriptions) | **confidential** — can be sensitive; never logged in full | `project_ra_item`, `project_task` |
| M2M client secret | secret | Secrets Manager only (`galaxy/dev/project-management/m2m-client-secret`) |
| PM→customer assignment (read, not owned) | confidential | party-account `identity_customer_assignment` |
| The five `galaxy.project-management.*` events | internal | `project_outbox` → hub → bus |

## Trust boundaries

1. **REST API** (`/tmf-api/projectManagement/v5`, 16 ops) — untrusted users (PM,
   order-ops, admin) over Cognito JWT; handler-side auth, no gateway authorizer.
2. **Event consumer** (SQS ESM) — consumes product-ordering event family + the
   orchestration jeopardy forward seam; events are **triggers, not data sources**
   (read current order back over M2M, ADR-0015).
3. **Outbound** — product-ordering read (fixed base URL), party-account read, hub
   publish. No caller-supplied URL anywhere.
4. **No inbound callbacks, no durable executions, no agents/UI in this change** (#7,
   #13, #20–23 own those seams).

## Key threats → required mitigations (build must not miss)

| # | Threat | Required mitigation (design ref) |
|---|---|---|
| T1 | **IDOR / cross-customer read** — PM reads/writes an unassigned customer's project, site, milestone, RAID or task (direct id, or via collection filter) | Cedar `readProjectData` / `manageProjectData` via delivered `policy.authorize` helper; collection = one decision + **row-filter** `WHERE customer_external_id = ANY(%s)`; direct item = **per-item** decision with `target_customer`; PM filter on unassigned customer → 403; 403 returns **no item data** (D8, §5) |
| T2 | **Authorization bypass / fail-open** — VP outage or a missing check lets a request through | Fail closed: VP unavailable → 503 `PolicyServiceUnavailable`, never access; every one of the 16 ops gated (reads `readProjectData`, writes `manageProjectData`); `denied`/`failed` audit entries (D8, §7, §9) |
| T3 | **Mass assignment** — PATCH sets `id`, `customerExternalId`, `source`, `externalId`, or a RAID/task field outside the closed set; unknown `fields=` attribute smuggled through | Closed Pydantic models + `additionalProperties: false`; patchable sets pinned per resource (`name/description/state` for project; `title/description/owner/dueDate/status` for RAID/task); non-patchable field → 400; `fields=` allow-list per schema, unknown → 400 (§1) |
| T4 | **Injection via filters / `fields=` / paging / `{id}`** | Parameterized SQL only (assigned-customer keys bound as parameters); `{id}` is a UUID path param — validate type before query; paging `offset`/`limit` bounded; no f-string/concat SQL anywhere (§2, §5) |
| T5 | **Untrusted event content** — a forged/stale/out-of-order product-ordering event or a hostile `place[]`/`relatedParty` poisons the projection | Event is trigger only: re-read current order over M2M before writing; dedupe on `detail.data.eventId` **before** any side effect; idempotent find-or-create + re-derive (redelivery/DLQ-redrive effect-free); malformed envelope → permanent ack, no partial write; consumer makes no Cedar call (queue policy is the boundary, AR-1) (D3, §3) |
| T6 | **Forward-seam trust** — the jeopardy signal (orchestration, undelivered) is an unvalidated external input when tests seed it | Validate the pinned payload shape (`orderId/orderItemId/jeopardy/reason/at`) before applying; roll-up **recomputes from projection rows**, never trusts a raw signal; milestone jeopardy reason names only the item id; inert until a real producer exists (D5, §3) |
| T7 | **Secrets leakage** — M2M secret or PII in code, env, logs, events, outbox payloads | Secret only in Secrets Manager, `GetSecretValue` scoped to the secret path on both functions; `assert_no_secrets` on every outbox envelope before the row write; outbox payloads carry ids + states only; RAID/task content never logged in full; `X-Correlation-Id` substituted, never echoed/logged raw (§7, §8) |
| T8 | **Event spoofing / publish abuse** — another client publishes as project-management | Dedicated M2M client bound to `sourceComponent == "project-management"` in the Cedar publish policy; other Clients denied; admin blanket permit requires `principal is User` so it never covers M2M (§5) |
| T9 | **Double-apply / replay** — sweeper republish or DLQ redrive duplicates projection rows or events | Dedupe table `(consumer, eventId)` + idempotent projection (T5); outbox rows returned by the work fn and published post-commit only (aborted txn rows never publish); `published_at` conditional update; consumers dedupe downstream (§2, D10) |
| T10 | **State-machine bypass** — RAID/task reopened from a terminal status, or transition log forged | `status` transition validated against the state machine inside the transaction (terminal → 409); `transitions` log appended server-side (`{from,to,at,by}` from the authenticated principal), never accepted from the payload (§1, D9) |
| T11 | **Least-privilege IAM drift** — consumer or router granted more than needed | Per-function policies per §7: router = DSQL + `ExecuteAPI:GalaxyIdentity` + JWKS + idempotency table + secret path; consumer = DSQL + dedupe table + secret path + queue/DLQ only, **no** `ExecuteAPI`; `cdk-nag` clean; tags per §7 |
| T12 | **#7 boundary leak** — appointments/reports surface shipped partially and insecurely | No appointment or report resource in the contract; the build ships exactly the 16 contracted ops — no extra routes "for later" (§ Non-Goals) |

## Galaxy-specific checks (pre-build reminders)

- **SSRF:** none by construction — no caller-supplied URL is fetched; the only
  outbound hosts are fixed stack-config values. Build must not add any URL from
  request/event data.
- **Callbacks:** none in this change; if build adds one, it needs HMAC/OAuth + replay
  protection and a new threat-model entry.
- **Agents/MCP:** none (#13). The contract stays TMF-conformant so the future Gateway
  tool surface inherits these controls.
- **Prompt injection:** N/A now; the future project-status agent must treat this API's
  outputs and event payloads as untrusted.
- **Correlation:** `correlationid` on every event; `orderid` where an order tie exists.

## Post-build verification (deferred)

Full STRIDE table, contract-level Schemathesis security cases, `git grep` secret scan,
`npm audit` / `pip-audit`, `cdk synth` + cdk-nag output, and real-Cedar verification
(the m-0015 lesson: assigned PM allowed, unassigned PM 403, non-order-ops write denied,
M2M publish allowed, other Clients denied) land in `factory/review-security.md` after
build.
