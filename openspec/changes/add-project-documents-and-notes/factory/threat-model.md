# Threat Model — add-project-documents-and-notes

- **Mode:** threat-model (after detailed design)
- **Reviewer:** security-reviewer
- **Date:** 2026-12-16
- **Inputs:** `design.md` (HLD + LLD), `proposal.md`, both spec deltas,
  `contracts/openapi/project-management.yaml` + `contracts/asyncapi/project-management.yaml`,
  ADR-0023 (presigned S3 upload), ADR-0029 (sync-only commands), board m-1499/m-1526/m-1748,
  AGENTS.md §7/§8.6.
- **Baseline:** AGENTS.md §7 (AWS constraints) and §8.6 (security).

## 1. Assets and data classification

| Asset | Classification | Where it lives | Notes |
|---|---|---|---|
| Document **content** (signed SOWs, MSAs, BOMs, permits, handoff forms) | **Confidential** — signed enterprise legal artifacts | S3 documents bucket, `project-documents/{projectId}/{documentId}/v{n}` (immutable) + `project-documents-staging/` (≤1 day) | The classification driver for this change. SSE (AWS-managed key), public access blocked, TLS-only bucket policy (delivered, inherited by new prefixes). |
| Document metadata (name, type, scope, author JWT sub, fileName, size, MIME) | Internal / pseudonymous | DSQL `project_document`, `project_document_version` | Author is a verified JWT sub, never client input. |
| Note text | Internal user content | DSQL `project_note` | User-controlled; rendered escaped, never sent to any agent in this change. |
| Required-document configuration | Internal | DSQL `project_document_requirement` | Admin-managed; platform-wide, not customer data. |
| Upload policy (MIME allow-list, max size, custom types) | Internal configuration | SSM `/galaxy/<env>/project-management/document-policy` | Non-secret; no credentials in it. |
| Presigned PUT/GET URLs | **Short-lived bearer credentials** | API responses only; never logged, never in events | 15-minute expiry, single object, condition-pinned. |
| Cognito JWTs, Cedar policy data | Credentials / authz data | Existing (identity-access) | No new secrets in this change; no model API keys touched. |
| Idempotency records (incl. the stored intent offer = a presigned PUT URL) | Ephemeral credential residue | DynamoDB `galaxy-idempotency` (existing, principal-scoped) | Stored URL is expired (15 min) long before any replay can use it — see §5 T-S3-4. |

**No new secrets** are introduced: no API keys, no model keys, no callback HMAC secrets (there are no callback endpoints — ADR-0029).

## 2. Trust boundaries and entry points

| # | Boundary | Entry points in this change | Authentication | Authorization |
|---|---|---|---|---|
| TB1 | Browser ↔ API Gateway (public internet) | `POST /document/uploadIntent`, `POST /document` (confirm), `GET /document`, `/document/{id}`, `/document/{id}/versions(/{version})`, `POST /document/{id}/content`, `GET /documentType`, `GET /documentUploadPolicy`, `GET/POST /documentRequirement`, `DELETE /documentRequirement/{id}`, `GET /documentRequirementStatus`, `GET/POST /note`, `GET/DELETE /note/{id}` — all on the existing project-management HTTP API | Cognito user JWT, handler-side validation (delivered pattern); 401 without it | Cedar `readProjectData` (reads/downloads; collections row-filtered, items per-item) / `manageProjectData` (intent, confirm, note create/delete, requirement config — **unrestricted admin only** for requirement config); `adminFullAccess` traverses; **fail closed** (unavailable → 503 `PolicyServiceUnavailable`, nothing stored, no URL issued) |
| TB2 | Browser ↔ S3 (the only direct client→storage edge) | Presigned **PUT** to `project-documents-staging/{projectId}/{uploadId}` (15 min, `Content-Type` pinned, `content-length-range: 0..max`); presigned **GET** of one final key (15 min, `response-content-disposition: attachment`, `response-content-type` = stored MIME) | Presigned URL = bearer credential for exactly one object | Issued only after the Cedar decision (TB1); S3 itself enforces the pinned conditions |
| TB3 | Service ↔ AWS (IAM) | Router execution role → S3 (two new prefix-scoped grants), SSM (`ssm:GetParameter` on one exact ARN), DSQL (existing), hub publish (existing M2M), DynamoDB idempotency (existing grant) | IAM role | Prefix-scoped, least privilege; cdk-nag acknowledgements extended verbatim (additive) |
| TB4 | Service ↔ product-ordering (M2M read-forward) | One batched `GET` per `documentRequirementStatus` query (orders → item product-spec refs, `fields=`-limited) | Existing project-management M2M client (audience already wired — no new caller) | Read-only; failure → 503 `UpstreamUnavailable`, never a false-satisfied status |
| TB5 | Event consumers (outbox → bus → SQS → AppSync) | 4 new event types on the existing bus; portal live bridge | Existing hub/M2M wiring | Payloads carry metadata only — **no S3 URLs, no file bytes, no secrets** (pinned); consumers dedupe on `data.eventId` |

**Not present in this change (verified against the design):** no callback/webhook
endpoints (no HMAC surface needed), no CPQ M2M inbound, no integration-hub
outbound calls or simulators, no agents or MCP tools (note text and document
metadata are explicitly never passed to any agent), no public S3 endpoints
(bucket public access blocked), no durable executions.

## 3. STRIDE table

Likelihood/impact rated for a **showcase** system on the public internet with
realistic (not adversarial-state) actors: an authenticated but malicious PM,
an external attacker without credentials, and an operational mistake.

### S — Spoofing

| ID | Threat | Affected element | L / I | Required mitigation | Design covers? |
|---|---|---|---|---|---|
| T-S1 | Attacker without a valid token reaches document/note routes | TB1 routes | L / M | Cognito JWT on every route, handler-side validation; 401 TMF `Error`, no data disclosed | **Yes** — HLD Security + LLD Handlers; spec scenario "Unauthenticated request is refused" |
| T-S2 | Caller spoofs document author / note author | `project_document_version.author`, `project_note.author` | L / M | Author taken from the verified JWT sub, **never client-supplied** (pinned in DDL comments and contract: `relatedParty` "from the verified token subject") | **Yes** — D6, Data model, Contracts |
| T-S3 | Spoofed/forged presigned upload (wrong object, wrong type, wrong size) | TB2 presigned PUT | L / M | S3 conditions pin `Content-Type` and bound `content-length-range`; S3 itself rejects deviation; confirm re-HEADs the **stored** object (declared values never trusted; stored type wins) | **Yes** — ADR-0023, LLD confirm steps 3–4 |
| T-S4 | Replayed/stolen presigned URL used by a third party | TB2 PUT and GET URLs | L / M | 15-min expiry, one exact key, condition-pinned; URLs never logged, never in event payloads; GET issued only post-Cedar. Residual: a leaked PUT can overwrite the *same* staging object within its window (same type/size) before the legitimate confirm — inherent bearer-credential exposure, accepted in ADR-0023 ("blast radius is one unpublished staging object") | **Yes** (accepted residual documented) — ADR-0023 Consequences; HLD Risks |
| T-S5 | Forged `documentRequirementStatus` response to bypass a handoff gate | TB1 status route; #15 consumer | L / H (gate integrity) | Status is **computed server-side per request**, read-only, no write path, no stored status to tamper with; product-ordering outage → 503, never empty/false-satisfied (#15 confirmed in m-1526 that a 503 must fail its gate) | **Yes** — D5, LLD status computation, m-1526 |

### T — Tampering

| ID | Threat | Affected element | L / I | Required mitigation | Design covers? |
|---|---|---|---|---|---|
| T-T1 | Tamper with an immutable version row or overwrite stored content | `project_document_version`, final S3 keys | L / H | Version rows never UPDATEd; `UNIQUE(document_id, version)`; final keys immutable per (document, version); no API path writes S3 outside the confirm copy | **Yes** — D2, Data model, ADR-0023 |
| T-T2 | Create a duplicate document for the same name+type+scope (versioning invariant break) | `project_document` header | M / M | `UNIQUE(name_key, document_type, customer_project_id, scope_key)` — the `scope_key` refinement exists precisely because unique indexes treat NULLs as distinct; OCC retry makes the loser version N+1 | **Yes** — D2, DDL, m-1748 D-L2 |
| T-T3 | Modify a note after creation (append-only invariant) | `project_note` | L / M | No update path exists (immutability by construction); delete is author-or-unrestricted-admin enforced **in the domain after** the Cedar decision; author from JWT | **Yes** — D6, LLD `deleteNote` |
| T-T4 | Mass assignment on document/note resources | TB1 POST bodies | L / M | Closed Pydantic models + `additionalProperties: false` on `DocumentCreate`/`DocumentUploadIntentCreate`/note create; **no PATCH endpoints exist** on either resource; every field re-validated server-side at confirm | **Yes** — Contracts, LLD Handlers |
| T-T5 | Config injection via the SSM policy parameter | SSM `document-policy` | L / M | Closed Pydantic parse; malformed JSON = read failure (cannot widen restrictions); cold-start failure → 503 `PolicyUnavailable` (fail closed); writer is an operator with SSM write access (trusted) | **Yes** — LLD Configuration (HLD question 5 pinned) |
| T-T6 | Path traversal / key injection into S3 via caller input | S3 keys | L / H | All keys server-generated from validated UUIDs (`projectId`, `uploadId`, `documentId`); "no caller-supplied path component ever reaches S3" (pinned); `uploadId` is a server-issued UUIDv4 | **Yes** — LLD Security and IAM |
| T-T7 | Header/URL injection via `fileName` in `response-content-disposition` | Presigned GET | L / M | Filename applied via server-side RFC 5987 `filename*=UTF-8''` percent-encoding; the value is a presigned-URL **query parameter**, not a response header. Residual: contract does not cap `fileName` length or forbid control characters — see finding **TM-2** (minor) | **Partially** — encoding is safe; input cap missing (TM-2) |

### R — Repudiation

| ID | Threat | Affected element | L / I | Required mitigation | Design covers? |
|---|---|---|---|---|---|
| T-R1 | Author disowns a note / uploader disowns a document | `author` columns, events | L / L | Author = verified JWT sub at write time; outbox events carry `correlationid` always; correlation id in every response header and logs | **Yes** — D6/D8, LLD |
| T-R2 | Rejected upload claimed as stored (audit gap) | Events, DSQL | L / L | Rejected operations write no outbox row and no rows (transaction never commits) — "rejected upload publishes nothing" is a spec scenario and a pinned test | **Yes** — D8, spec, Tests |

### I — Information disclosure

| ID | Threat | Affected element | L / I | Required mitigation | Design covers? |
|---|---|---|---|---|---|
| T-I1 | **IDOR:** PM reads/downloads another customer's documents or notes | TB1 reads, `POST /document/{id}/content` | M / H | Per-item Cedar decision on the item's `customerProjectId` → customer vs `assignedCustomers`; collections row-filtered; presigned GET generated **only after** the decision; 403 discloses no metadata; spec scenarios for both documents and notes; portal access-refused state | **Yes** — D7, LLD reads, spec delta |
| T-I2 | Presigned URL leakage via logs, events, step results, error messages | All URL surfaces | L / H | URLs never logged, never in event payloads (payload = metadata only), never in error messages ("no error leaks" pinned: no S3 keys beyond the caller's own uploadId context, no presigned URLs, no Cedar internals, no stack traces); no durable steps exist, so no step-result surface | **Yes** — LLD Security, Error model. Verify at code review that Powertools logging does not capture response bodies (code-stage check) |
| T-I3 | Unauthenticated enumeration of projects/sites/orders via belong-to checks | intent/confirm/status | L / L | Belong-to violations are 400 `ScopeTargetNotInProject` only **after** Cedar on the named project; unknown project → 404; no cross-customer oracle (the Cedar decision gates before any scope probe) | **Yes** — LLD Handlers order of operations |
| T-I4 | Policy/vocabulary disclosure via `GET /documentType` / `GET /documentUploadPolicy` to any authenticated caller | TB1 | L / L | Deliberate: platform-wide, not customer data (pinned rationale); discloses only the MIME allow-list and size limit — negligible | **Yes** (accepted) — LLD reads |
| T-I5 | Staging objects readable by other tenants | S3 staging prefix | L / M | Staging keys are unguessable UUIDv4 paths; no API lists or serves staging; bucket public access blocked; 1-day lifecycle GC; router role's staging grant is prefix-scoped | **Yes** — ADR-0023, IAM deltas |
| T-I6 | Presigned PUT URL persisted in the idempotency store | DynamoDB `galaxy-idempotency` | L / L | The stored original offer is a dead credential after 15 min; table is existing, principal-scoped, platform-managed | **Yes** (accepted residual) — LLD Idempotency scoping |

### D — Denial of service

| ID | Threat | Affected element | L / I | Required mitigation | Design covers? |
|---|---|---|---|---|---|
| T-D1 | Oversized uploads exhaust storage/bandwidth | S3, confirm | L / M | Size bounded twice: `content-length-range` at S3 (hard) + HEAD re-check at confirm; declared-size check at intent before any S3 touch | **Yes** — ADR-0023 |
| T-D2 | Intent spam creates unbounded staging objects | S3 staging | L / L | Each object ≤ max size; 1-day lifecycle expiry bounds garbage; API Gateway throttling (platform) applies; no per-principal rate limit designed — noted as informational (TM-4) | **Partially** (lifecycle + platform throttling; no app-level rate limit) |
| T-D3 | Status-query read-forward amplification (every query calls product-ordering) | product-ordering | L / M | One batched `fields=`-limited call per query; optional ≤10 s in-memory cache; showcase volumes trivial | **Yes** — LLD status step 2, NFRs |
| T-D4 | Cedar outage takes down document/note access | TB1 | L / M | Fail closed by design — availability loss is the accepted trade for never disclosing data (spec scenario "Policy decision unavailable fails closed") | **Yes** (accepted) — D7 |

### E — Elevation of privilege

| ID | Threat | Affected element | L / I | Required mitigation | Design covers? |
|---|---|---|---|---|---|
| T-E1 | Scoped PM mutates platform-wide requirement configuration | `/documentRequirement` | L / H | **Unrestricted admin only** (`adminFullAccess` permit); scoped PM gets 403 — `manageProjectData`'s customer context deliberately does not apply | **Yes** — LLD requirement config |
| T-E2 | Non-author deletes another's note | `DELETE /note/{id}` | L / M | Cedar `manageProjectData` first, then **in-domain** author-or-unrestricted-admin check (JWT sub equality), 403 otherwise; spec scenario pins it | **Yes** — D6, LLD `deleteNote` |
| T-E3 | PM confirms an upload staged by a different PM of the same project | confirm leg | L / L | `uploadId` is an unguessable server-issued UUIDv4; both parties are authorized for the same project; the pinned `Content-Type`/size cannot be altered by the confirmer; the object is unpublished garbage until confirmed. The design's claim "resolved only to the caller's own staging key" is **not backed by a specified server-side binding** — see finding **TM-1** (minor) | **Partially** — unguessability + same-project authorization contain it; no explicit binding (TM-1) |
| T-E4 | Router role over-privileged on the documents bucket | IAM | L / M | Grants are prefix-scoped to the two new prefixes only; `project-reports/*` grant untouched; CopyObject source+destination scoped; ListBucket with prefix condition; cdk-nag clean at build | **Yes** — LLD IAM/CDK deltas (verify `cdk synth` output at code review) |
| T-E5 | Confused deputy: presigned URL authorizes writes outside staging | TB2 | L / L | The SigV4 signature covers the exact key; a PUT to any other key fails signature verification | **Yes** (by construction) |

## 4. Galaxy-specific checks

| Check | Result | Evidence |
|---|---|---|
| **SSRF via registry URLs** (allowlist; block private/link-local/metadata) | **N/A — covered.** No caller-supplied URL is fetched anywhere in this change; the only outbound URLs are server-generated presigned S3 URLs and the fixed product-ordering endpoint. No registry, no connector, no simulator. | design.md LLD Integration/Security ("SSRF: no caller-supplied URL is fetched anywhere") |
| **Callback spoofing** (HMAC or OAuth, replay protection) | **N/A — covered.** No callback endpoints exist (ADR-0029 sync-only; the hub is not involved on the upload path). Nothing to authenticate inbound beyond the Cognito JWT. | design.md LLD Integration ("Callback endpoints: none"), IAM deltas item 5 |
| **IDOR** (PM sees only assigned customers, enforced by Verified Permissions) | **Covered.** Every read/download makes a Cedar decision (collections: one decision + row-filter; items: per-item via the item's `customerProjectId`); presigned GETs are generated only after the decision; fail closed; spec scenarios for documents and notes both pin 403-with-no-disclosure; portal renders access-refused on direct navigation. | D7, LLD reads, spec delta "Documents and notes are scoped to assigned customers" |
| **Prompt injection through tool outputs/documents; agent tool overreach** | **N/A — covered.** No agents and no MCP tools in this change; note text and document metadata are explicitly never passed to any agent (pinned in LLD Agents and MCP); documents are not agent-readable surfaces yet. When the project-status agent later exposes `getDocumentRequirementStatus`, it is a read-only tool with a closed input — the design pre-commits to that shape. | LLD Agents and MCP; HLD Agents and MCP |
| **Secrets in durable step results, logs or events** | **Covered.** No new secrets exist; no durable steps exist (plain Lambdas); event payloads carry metadata only (no S3 URLs, no bytes); presigned URLs never logged; error messages pinned to leak nothing. **Code-review carry-forward:** verify Powertools logging does not capture response bodies containing `uploadUrl`/`downloadUrl`, and that the idempotency store's stored offer (an expired URL) is acceptable as-is. | LLD Security, Error model, Outbox rows |
| **Mass assignment in TMF PATCH** | **Covered.** No PATCH endpoints exist on `document`, `note` or `documentRequirement` (disable = delete); all create bodies are closed (`additionalProperties: false`) and every field re-validated server-side; author/scope fields are never client-authoritative. | Contracts, LLD Handlers |
| **DLQ replay safety (idempotency)** | **Covered.** No new consumers are provisioned; the four events ride the existing outbox/sweeper/hub path with at-least-once delivery and consumer dedupe on `data.eventId`; commands carry principal-scoped `Idempotency-Key` with duplicate-returns-original on intent, confirm, note-create and requirement-create. | D8, LLD Idempotency, AsyncAPI envelope invariants |
| **Region / banned services (§7)** | **Covered.** All regional resources in us-east-2 (existing stack); no VPC, no NAT, no cross-Region feature, no Lambda@Edge/StackSets; no new Lambda/queue/bucket/hourly-charged service (D10). | LLD AWS fit, IAM/CDK deltas |
| **Least-privilege IAM + cdk-nag** | **Covered at design level.** Prefix-scoped grants on the existing router role only; SSM read scoped to one exact ARN; cdk-nag acknowledgements extended verbatim. **Code-review carry-forward:** run `npx cdk synth` and read the cdk-nag output for the additive grants. | LLD IAM/CDK deltas |
| **Frontend token handling / XSS** | **Covered at design level.** Tokens in memory only (never `localStorage`); note text stored verbatim and always escaped on render (no HTML, no `dangerouslySetInnerHTML` implied); downloads carry `Content-Disposition: attachment` so a malicious "PDF" cannot render inline from the S3 origin. **Code-review carry-forward:** grep the portal diff for `dangerouslySetInnerHTML` and token persistence. | LLD Portal, HLD Risks (note text), ADR-0023 |
| **Content authenticity of gated documents** | **Residual risk, accepted.** The checklist gate verifies *existence* of a current-version document of the required type, not its authenticity — an authorized PM can upload any allow-listed file as a `signedHandoffForm`. No spec requirement asks for approval/authenticity workflows; noted as a product-level residual (TM-5), not a design defect. | spec delta "Required document types are configuration and gate a checklist status" |

## 5. Findings and verdict

### Findings

| ID | Severity | Location | Finding | Fix guidance | Owner |
|---|---|---|---|---|---|
| **TM-1** | minor | design.md › Handlers › `createDocument` (confirm) step 3; LLD Security ("`uploadId` … resolved only to the caller's own staging key") | The confirm leg derives the staging key from the request's `(customerProjectId, uploadId)` and HEADs it, but **no server-side binding of `uploadId` → issuing principal is specified**. The security claim "resolved only to the caller's own staging key" is therefore not backed by a mechanism. Containment today: `uploadId` is an unguessable UUIDv4, the confirmer must hold `manageProjectData` on the same project, and the pinned Content-Type/size cannot be altered — so exploitation requires already leaking a URL to a co-authorized colleague (T-E3, T-S4 class). | Either (a) record the binding where it costs nothing — e.g. store `{uploadId → principal, projectId, issuedAt}` in the idempotency/DynamoDB layer at intent and verify at confirm — or (b) restate the design claim honestly: the staging key is derivable from request inputs and access is contained by UUID unguessability + same-project authorization. Option (b) is acceptable for a showcase; the claim must match the mechanism. | technical-designer |
| **TM-2** | minor | contracts/openapi/project-management.yaml › `DocumentCreate.fileName`, `DocumentUploadIntentCreate.fileName` (and `name`, `description`) | `fileName` has `minLength: 1` but **no `maxLength` and no control-character restriction**; `name`/`description` likewise uncapped. The RFC 5987 server-side encoding makes disposition injection safe, but unbounded strings flow into DSQL `text` columns, event payloads and logs. | Pin `maxLength` on `fileName` (suggest 255) and `name`/`description` (suggest 500/2000) in the contract, and reject control characters (C0/C1) in `fileName` at the Pydantic boundary. Cheap, keeps the version-row and event payloads bounded. | technical-designer |
| **TM-3** | minor (informational) | design.md › Configuration › `GetParameter` failure behavior | "Serve last-known-good **if the cache holds one (any age)**" means a policy *tightening* (e.g. removing a MIME type after an incident) is not guaranteed to take effect within the advertised ≤30 s TTL while SSM is unavailable and warm environments persist. The design's rationale ("a stale restriction is still a restriction") holds for loosening, not tightening. | No change required for PASS; record the tightening caveat as an accepted risk in ADR-0023's Consequences (one sentence) so operators know an SSM outage can delay a restriction rollout. | technical-designer |
| **TM-4** | minor (informational) | design.md › Handlers › `createDocumentUploadIntent` | No application-level rate limit on intent issuance; a compromised/abusive authenticated PM can create many staging objects (each ≤ max size). Bounded by the 1-day lifecycle and platform API Gateway throttling. | Accept as-is for a showcase; if abuse is ever observed, add a per-principal intent cap in the idempotency layer. No design change now. | — (noted) |
| **TM-5** | minor (informational) | spec delta › "Required document types are configuration and gate a checklist status" | The gate verifies document *existence*, not authenticity — any authorized PM can satisfy a required type with any allow-listed file (no approval/sign-off workflow). This is a product-level residual consistent with the delivered spec scope, not a design defect. | None for this change. If authenticity gating is ever required, it is a new OpenSpec change (approval state on documents). | — (noted) |

### Threat-model mitigations verified

| Required mitigation | Verified in design? |
|---|---|
| AuthN on every route (incl. the two new "any authenticated caller" reads — deliberate, non-customer data) | Yes |
| Authorization via Verified Permissions, fail closed, per-item for downloads | Yes |
| Presigned upload: server-side MIME + size enforcement at intent **and** confirm (not client-side only); S3 conditions as a hard backstop | Yes |
| Presigned upload: server-generated keys, no caller-supplied path component (no traversal) | Yes |
| Presigned URLs: short-lived, single-object, never logged, never in events, issued only post-Cedar | Yes (code-review carry-forward: logging capture) |
| IDOR: assigned-customer scoping on reads, downloads and commands | Yes |
| Checklist gate: computed, read-only, fail-closed 503, never false-satisfied; #15 contract confirmed (m-1526) | Yes |
| Note immutability: no update path; author-or-admin delete in-domain after Cedar; author from JWT | Yes |
| Version integrity: immutable version rows, UNIQUE constraints, `scope_key` refinement for the NULL-distinctness hole | Yes |
| SSM policy: closed schema, malformed = read failure, cold-start fail-closed | Yes (TM-3 caveat noted) |
| Mass assignment: closed models, no PATCH | Yes |
| SSRF / callback spoofing / prompt injection / agent overreach | N/A — no surface (verified absent) |
| Secrets: none new; none in code/logs/events/step results | Yes |
| IAM least privilege + cdk-nag | Yes at design level (code-review carry-forward: `cdk synth`) |
| DLQ/event replay safety: dedupe on eventId, principal-scoped idempotency keys | Yes |
| ADR-0029 sync-only §8.2 deviation | **Acceptable.** The deviation is recorded, reasoned (interactive ops; the async leg is browser→S3, which no queue can model) and keeps every §8.2 invariant that matters (Idempotency-Key, one idempotent handler, duplicate-returns-original). No async path is required by any spec scenario. No security consequence. |

### Verdict

**PASS** — no blocker or major findings. The design's security posture is
strong for the presigned-upload attack surface: enforcement is layered
(policy at intent, S3 conditions at PUT, HEAD re-check at confirm with stored
values winning), keys are entirely server-generated, authorization precedes
every credential issuance, and the checklist gate is computed and fail-closed.
Five **minor** findings are listed above (two actionable by
technical-designer: TM-1 binding claim, TM-2 contract caps; three
informational). Per the verdict rules, minors do not block; they are posted
to the board for the technical-designer to answer.

**Code-review carry-forwards** (for the `review-security` stage after build):
1. Powertools logging must not capture `uploadUrl`/`downloadUrl` response bodies.
2. `npx cdk synth` → read cdk-nag output for the additive grants/lifecycle rule.
3. Portal diff: no `dangerouslySetInnerHTML`, no tokens in `localStorage`.
4. Confirm the stored-type-wins MIME check and the RFC 5987 filename encoding in code.