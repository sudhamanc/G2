# Threat Model — LEAN SKETCH (pre-build, FAST TRACK)

**Change:** add-project-reporting-and-appointments · **Stage:** threat-model (lean sketch)
**Reviewer:** security-reviewer · **Date:** 2026-12-09
**Scope note:** this is a lightweight pre-build pass. The FULL threat model (complete STRIDE
table, boundary enumeration) and the post-build security review happen AFTER build, before
archive. This sketch names the genuinely new security surface of #7 and the required
mitigations the build MUST honor; the later full review verifies each one with file:line
evidence.

**Inputs read:** proposal.md, specs/project-management/spec.md (delta), design.md (HLD D1–D9 +
LLD §1–§10), contracts/openapi/project-management.yaml (9 new operations + schemas),
contracts/asyncapi/project-management.yaml (2 new events), ADR-0018/0019, and the
add-project-management-core (#6) design for the delivered Cedar model (`readProjectData` /
`manageProjectData`, ICA-09 row-filter, ICA-12 DSQL pattern, fail-closed policy service).

---

## 1. Assets and data classification

| Asset | Class | Notes |
|---|---|---|
| Appointment records (participants id/role/**name**, place, window, category) | Internal business data | Participant names are display strings, never secrets (design §Security). No credentials, no PII beyond names. |
| Status-report snapshots + exported PDFs | Internal business data | Project health, milestones, jeopardy reasons, open RAID, upcoming appointments — inherits the project's customer-scoping classification. |
| Presigned download URLs | **Bearer credentials** (short-lived) | 15-min TTL, single-object. Treat as secrets in transit: never logged. |
| M2M publisher secret | Secret | Unchanged from #6 — Secrets Manager only, no new secret. |
| Command-queue envelopes (incl. `principal`) | Trust-bearing input | The `principal` assertion is only as trustworthy as the producer — see R1. |
| Cognito JWTs / Cedar decisions | AuthN/AuthZ | Delivered platform; unchanged. |

No new secret, no new SSM parameter, no new Cedar action (D7). No PII beyond participant
names enters event payloads or (there are none) durable step results.

## 2. Trust boundaries and entry points (new in #7)

1. **REST sync entry** — CPM/ops (Cognito JWT) → API Gateway HTTP API → router Lambda.
   Handler-side JWT verification + per-operation Cedar decision (fail closed).
2. **Async command entry (NEW)** — producer → SQS `project-management-commands` (+ DLQ) →
   command consumer Lambda → **same** handler as the router (D6). ⚠ Producer authorization
   is unspecified in the design — see R1.
3. **S3 export path (NEW)** — router role `PutObject` + presigned `GetObject` on
   `project-reports/*` only; the presigned URL is the only caller-facing artifact.
4. **Event egress (extended)** — two new event types through the existing `project_outbox`
   and hub publish boundary (M2M); no new consumer, no new listener registration.
5. **Not present:** inbound callbacks/webhooks (none in this change), caller-supplied URL
   fetches (none — no SSRF surface), agents/MCP tools (project-status agent is #13),
   JSONata mappings (none), durable executions (none, D9).

## 3. Top risks (STRIDE sketch) — severity + required mitigation + design coverage

| # | Threat (STRIDE) | Element | Sev | Required mitigation the build MUST honor | Design covers? |
|---|---|---|---|---|---|
| **R1** | **Spoofing / Elevation — command-queue principal trust.** The async envelope carries `principal`; the consumer rebuilds the acting context from it and decides against it. The design never restricts **who may `sqs:SendMessage`** to `project-management-commands`. Any principal with broad SQS write could impersonate any PM (book/patch appointments, generate reports) — and, because idempotency keys are principal-scoped, potentially retrieve another principal's cached idempotency result. | SQS command queue + `command_consumer.py` | **major** | (a) Restrict `sqs:SendMessage` on the command queue **and DLQ** to trusted internal principals only (queue policy / least-privilege IAM in CDK — no user-facing or cross-service write); (b) consumer fails closed: absent/malformed `principal`, unknown `command`, or invalid envelope → permanent reject (logged + acked), never executed; (c) state the trust invariant ("envelope principal is an assertion by a trusted producer") in `commands.py` and pin it with a test; (d) the Cedar decision runs on **every** message — no internal-command shortcut. | **Partial** — D6/§4/§7 specify consumer behavior and fail-closed decisions, but producer authorization / queue policy is unspecified. **Board challenge posted to technical-designer** (non-blocking; build implements the restriction). |
| R2 | **IDOR — cross-customer appointment/report access.** A PM reads/exports/patches another customer's appointment or report by id, or lists across customers. | All 9 new operations | major (if unmitigated) | Per-item Cedar decision resolving the item's project `customer_external_id` for every direct-item op (get/patch appointment, jeopardy summary, report get/generate/export); collections row-filtered (`WHERE customer_external_id = ANY(...)`, ICA-09); unassigned PM → 403 with **no item data**; policy service unavailable → 503 (fail closed). No new actions (D7). | **Yes** — D7, §5, spec scenarios (both scoping scenarios). |
| R3 | **Tampering — mass assignment on TMF646 PATCH.** Caller sets `customerProjectId`/`siteId` (scoping keys) or `status` outside the state machine via patch. | `patchAppointment` | major (if unmitigated) | Closed patch payload (`additionalProperties: false`) against `{category, description, validFor, relatedPlace, relatedParty, relatedEntity, status}`; `customerProjectId`/`siteId` readOnly/non-patchable → 400 on attempt; `status` only through the validated state machine; **`created_by` derived from the verified JWT `sub`, never from the request body**. | **Yes** — D1 + contract (closed payloads, readOnly keys); `created_by` sourcing is a build detail — honor it. |
| R4 | **Tampering/Repudiation — state-machine bypass.** Reschedule after confirmation, or a disallowed transition (e.g. `initialized → completed`), or any patch on a terminal state. | `appointments.py` state machine | major (integrity) | Validate the whole transition **inside** the DSQL transaction (OCC retry re-validates against committed state); reschedule fields (`validFor`/`relatedPlace`/`relatedParty`) accepted only while `initialized`, else 409 `StateConflict`; terminal states reject any patch; every accepted transition appends `{from,to,at,by}` to the append-only `transitions` log + sets the timestamp column; a rejected transition commits nothing **and publishes nothing** (outbox row written only in the successful txn). | **Yes** — D2/D3, ADR-0018, Flow 2. |
| R5 | **Information disclosure — presigned URL leakage.** The download URL is a bearer credential; leakage via logs, events, or a long TTL widens exposure. | `reports.py` export | major (if unmitigated) | 15-min TTL (`REPORT_DOWNLOAD_TTL_SECONDS` default 900), single-object scope, generated **only after** the Cedar decision; URL appears **only** in the API response body — structured logs carry the report id, never the URL; never in event payloads; router role `s3:GetObject` scoped to `project-reports/*` (prefix least-privilege); documents bucket stays non-public (cdk-nag). | **Yes** — D5, §7, contract `StatusReportExportResult`. |
| R6 | **Tampering — S3 key injection / path traversal.** Caller influences the object key (e.g. via a crafted id or filename) to overwrite/read another prefix. | export `PutObject` | minor | Keys are **server-generated from validated UUIDs** (`project-reports/{projectId}/{reportId}.pdf`); validate both ids as UUIDs before key construction; no caller-supplied filename or path component anywhere. | **Yes** — §6 ("a caller cannot influence the key"). |
| R7 | **Tampering — content injection into the PDF render.** Report content (participant names, place names, `description`, RAID text, jeopardy reasons) is caller-influenced text rendered by fpdf2; markup/HTML interpretation or control characters could forge report content or break rendering. | `pdf.py` | minor | Render with **plain-text APIs only** (`cell`/`multi_cell`) — never `write_html`, never template/markup interpretation of untrusted strings; bound input lengths at the Pydantic boundary (the contract declares **no `maxLength`** on `description`, `category`, participant `name`/`role`, place `name` — add caps in code); strip/reject control characters; render failure → contained 500 with no internal detail. | **Partial** — renderer choice (fpdf2, pure Python) is decided; injection guidance and length caps are not stated. Build must honor. |
| R8 | **Information disclosure — jeopardy roll-up / report cross-customer leakage.** The read-time aggregation (D4) or a report snapshot includes another customer's milestones/RAID/appointments. | `getJeopardySummary`, report generation | major (if unmitigated) | Per-item Cedar decision on the requested project **before** any aggregation query; the roll-up query is scoped to that project's milestones only (join through `project_customer_project`); snapshots contain only the project's own projections; no roll-up path without a scoping decision. | **Yes** — D4, Flow 5, §5. |
| R9 | **Elevation — async consumer bypassing authorization.** The queue path skips or weakens the Cedar decision the REST path enforces. | `command_consumer.py` | major (if unmitigated) | Consumer invokes the **same** handler and makes the **same** Cedar decision (fail closed); denied command = permanent outcome (logged + acked), transient = redelivery → DLQ after 5; closed Pydantic envelope model; no response queue (results observable only through the authorized API). Conditional on R1's producer restriction. | **Yes** — D6, Flow 3, §4 (with R1 caveat). |
| R10 | **Information disclosure — PII/secrets in events.** `AppointmentCreateEvent` carries the full resource (participant names); a secret or presigned URL could ride an event payload. | `events.py` + `project_outbox` | minor | `assert_no_secrets` on every outbox envelope before the row is written (design §7); participant names are display strings, never secrets; no presigned URL or credential in any payload; event authorization stays at the hub M2M publish boundary (unchanged); consumers dedupe on `data.eventId`. | **Yes** — D8, §7, AsyncAPI contract. |
| R11 | **Denial of service — unbounded payloads / snapshots.** Huge strings, unbounded arrays, or oversized snapshots stress jsonb storage, events and the PDF render. | create/patch, report generation | minor | Closed models + paging (`offset`/`limit` + totals headers); cap `limit` and string lengths (see R7); showcase-scale snapshots (dozens of rows/project — design risk note); report generation stays a bounded synchronous operation (D9). | **Partial** — paging yes; length caps not stated. Build must honor. |
| R12 | **Repudiation/double-effect — DLQ replay and redelivery.** A redelivered or redriven command creates a second appointment/report or double-publishes. | Idempotency + OCC | major (if unmitigated) | `Idempotency-Key` **required** on every command (sync REST and async envelope; missing → 400 `MissingIdempotencyKey`); shared principal-scoped `IdempotencyGateway` returns the original result on duplicate; state machine validated in-transaction so a stale command's rejected transition is a permanent 409 (acked, never retried into a double effect); export is effect-free (idempotent `export_key` set); outbox double-publish is effect-free (consumer dedupe). | **Yes** — D6, §2 OCC table, §8.2. |
| R13 | **Secrets exposure.** New secret leaks via code, env, logs, events or the repo. | config + logging | minor | No new secret/SSM parameter (design §7/§8); M2M secret stays in Secrets Manager only; presigned URLs never logged (R5); Powertools structured logs carry ids, not credentials; `git grep` clean at the post-build security review. | **Yes** — §7, §8. |

## 4. Galaxy-specific checks (AGENTS.md §8.6)

| Check | Verdict for #7 |
|---|---|
| SSRF via registry URLs | **N/A — no surface.** No caller-supplied URL is ever fetched (design §6); the only outbound calls are the hub publish boundary (stack-configured URL, existing M2M identity) and S3 presign (local signing, no fetch). |
| Callback spoofing (HMAC/OAuth, replay) | **N/A** — no inbound callbacks in this change (design §7). |
| IDOR (PM sees only assigned customers, Verified Permissions) | **Covered** — R2/R8: per-item Cedar decisions + ICA-09 row-filter, fail closed, no new actions (D7). Build verification with real Cedar is already in the test plan (§5, m-0015 lesson). |
| Prompt injection / agent tool overreach | **N/A in this change** — no agents or MCP tools (project-status agent is #13). Forward note for #13: these contracts become the AgentCore Gateway tool surface; keep them strictly TMF-conformant, treat tool output/documents as untrusted, and add confirmation for side-effecting tools (create/patch appointment, generate report) per AGENTS.md §2.5. |
| Secrets in step results / logs / events | **Covered** — no durable steps (D9); `assert_no_secrets` on outbox envelopes; presigned URLs never logged (R5/R10/R13). |
| Mass assignment in TMF PATCH | **Covered** — R3: closed payloads, non-patchable scoping keys, `created_by` from the verified principal. |
| DLQ replay safety (idempotency) | **Covered** — R12: required idempotency keys, principal-scoped gateway, in-transaction state machine, effect-free export. |
| IAM least privilege / cdk-nag | **Covered by design, verify at build** — router role gains only `s3:PutObject` + `s3:GetObject` on `project-reports/*`; new command-consumer role is scoped per §7 (DSQL connect, `ExecuteAPI:GalaxyIdentity`, idempotency DDB, M2M secret path, command queue + DLQ, logs); no new stack; `cdk-nag` clean; `us-east-2`; no VPC. The post-build review runs `cdk synth` + cdk-nag output. **Add the R1 queue-policy restriction to the CDK work.** |
| Dependency audit | fpdf2 is a new runtime dependency (pure Python, no native deps) — `uvx pip-audit` at the post-build review; keep it pinned in the lockfile. |

## 5. Gaps the build must close (carried into the post-build security review)

1. **R1 (major):** command-queue producer authorization is unspecified — restrict
   `sqs:SendMessage` on `project-management-commands` + DLQ to trusted internal principals
   (CDK queue policy / IAM), fail closed on malformed envelopes, and pin the trust invariant
   with a test. Board challenge posted to technical-designer (non-blocking).
2. **R7/R11 (minor):** PDF render with plain-text APIs only; add string-length caps at the
   Pydantic boundary (contract declares none on the free-text fields).
3. Everything else in §3 is design-covered; the post-build review verifies implementation
   against each row (file:line evidence), plus the standard checks: authn on every route,
   parameterized SQL only, no `eval`/`exec`, secrets grep, `npm audit`/`pip-audit`, cdk-nag.

## 6. Verdict

**PASS (lean sketch).** The design covers every focus area of the handoff with concrete
mitigations (Cedar scoping reuse, closed payloads, in-transaction state machine,
presigned-URL hygiene, idempotent async entry, secret-free events). The one genuine gap —
command-queue producer trust (R1) — is flagged as a required build mitigation and raised on
the board; it does not block the build, and the full threat model + security review after
build will verify it (and every other row) with file:line evidence.

*Full threat model (complete STRIDE table + boundary enumeration) and the security review
follow AFTER build, before archive — per the factory's FAST TRACK instruction.*