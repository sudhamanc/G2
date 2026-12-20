# Security Review — add-project-documents-and-notes

- **Mode:** review-security (after tests pass)
- **Reviewer:** security-reviewer
- **Date:** 2026-12-20
- **Inputs:** `factory/threat-model.md` (TM-1/TM-2/TM-3 resolutions closed at
  design d4d788cf, ADR-0023 88939891), `design.md` (› Security and IAM,
  › Error model, › Configuration), `services/project-management/src/project_management/{documents,notes,document_storage,upload_policy,models}.py`,
  `infra/lib/project-management-stack.ts` (task-7.1 grants, commit 184a1f99),
  `contracts/openapi/project-management.yaml`, `packages/py-common` (secrets /
  idempotency / handler), portal diff (commit a2c318af).
- **Baseline:** AGENTS.md §7 / §8.6; the threat model's code-review
  carry-forwards (§5).

## 1. Verdict

**CHANGES_REQUESTED** — one **major** finding (SR-PD-1: the idempotency
secret guard rejects every production upload-intent response because the
presigned PUT URL trips the guard's patterns; the core upload flow is dead
in production). One **minor** design-wording finding (SR-PD-2). All
threat-model mitigations are delivered in code except the two items below;
the presigned-URL flow itself does not leak credentials — it *breaks*
against the platform guard, which is fail-closed (no leak, but no feature).

| # | Severity | Owner | Board | Summary |
|---|---|---|---|---|
| SR-PD-1 | **major** | backend-developer | m-2384 | Idempotency store's `assert_no_secrets` fires on the intent response's presigned PUT URL in production (`X-Amz-Credential=ASIA…` + `X-Amz-Security-Token=…` match the AKIA/ASIA and secret=value patterns) → `SecretLeakError` → unmapped → generic 500. Every `POST /document/uploadIntent` fails in production. |
| SR-PD-2 | minor | technical-designer | m-2385 | Design claims a `content-length-range` condition on the presigned PUT (design.md:439/943/1261-1262/1270/1538) — that condition does not exist for presigned PUTs. The delivered mechanism (Content-Type pinned via signature; size enforced at confirm by HEAD re-check + 1-day lifecycle backstop) is safe; the wording must match the mechanism (the TM-1 principle). |

## 2. Findings in detail

### SR-PD-1 (major) — presigned URL vs the idempotency secret guard

**Where:** `packages/py-common/src/galaxy_common/idempotency.py:471`
(`_apply_guards` → `assert_no_secrets(parsed, context="idempotency response
body")`, invoked on every successful execution, line 276) ×
`services/project-management/src/project_management/documents.py:1027-1032`
(`create_document_upload_intent_handler` = `tmf_handler(...,
idempotency=IdempotencySpec(required=True))`) ×
`document_storage.py:109-128` (the presigned PUT).

**Mechanism.** The intent's 200 body carries `uploadUrl` — a presigned PUT
URL. In production the router's credentials are temporary STS credentials,
so `generate_presigned_url` embeds `X-Amz-Credential=ASIA…` and
`X-Amz-Security-Token=…`. Verified empirically against the delivered
patterns (`galaxy_common.secrets`): the AKIA/ASIA pattern matches the
credential's access-key id and `_SECRET_KV_RE` matches `Token=…`; the URL
exemption in `assert_no_secrets` skips **only** the bare-token pattern
(secrets.py:230-236), so both patterns fire → `SecretLeakError` → the
decorator deletes the IN_PROGRESS record and propagates →
`map_exception` (tmf.py:160-192) does not map `SecretLeakError` → the
handler factory contains it as a generic 500. **Every upload intent fails
in production.**

**Why the suites missed it.** The contract/integration harness `_FakeS3`
presigns a plain URL without SigV4 parameters; the security suite does not
drive the intent response through the real `IdempotencyGateway` with a
realistic presigned URL. A test gap, not a counter-proof.

**Why the design intends the URL to be stored.** Threat model T-I6
(accepted residual: "the stored original offer is a dead credential after
15 min; table is existing, principal-scoped") and design › LLD Idempotency
scoping. The report-export precedent (`reports.py:494-496`) avoids the
collision by leaving the presigned-URL response **without** idempotency —
but intent cannot: §8.2, the spec's idempotency scenarios and T-I6 all
require the gateway on intent, and stripping the URL from the stored
response would break duplicate-returns-original.

**Fix guidance (posted m-2384).** Narrow exemption in
`packages/py-common/src/galaxy_common/secrets.py`: a string containing
`X-Amz-Signature=` (the SigV4 presigned marker) skips the AKIA/ASIA pattern
and the secret=value KV pattern — the signature *is* the ephemeral bearer
credential whose storage T-I6 accepts (the URL already skips the
bare-token pattern the same way). Every other pattern keeps firing on every
string, so a real secret smuggled into the same body still fails closed.
Regression test: a realistic presigned URL passes the guard inside an
idempotent response while a genuine secret-shaped value in the same body
still raises. Do **not** drop idempotency from intent; do **not** strip the
URL. Security-reviewer re-verifies in-thread (m-2384) before PASS.

**Security posture note.** The failure mode is fail-closed (nothing
stored, nothing leaked) — this is a production-availability defect of the
delivered feature, not a confidentiality hole. It is major because the
change's core flow is dead at deploy time.

### SR-PD-2 (minor) — `content-length-range` wording vs the delivered mechanism

**Where:** `design.md:439, 943, 1261-1262, 1270, 1538` vs
`document_storage.py:19-23` (module docstring) + `documents.py:482-483`.

A presigned **PUT** URL cannot carry an S3 `content-length-range` condition
(that is a POST-object-policy feature). The implementation correctly
documents this and enforces the size bound at confirm by re-HEADing the
stored object (`FileTooLarge`, stored size wins), with the 1-day staging
lifecycle as the orphan backstop and the declared-size check at intent
(`documents.py:423`) bounding the honest case. **The security property
holds**: an oversized or lying-size upload never becomes a document —
confirm rejects it, nothing is stored, no row, no outbox row, no event.
Residual delta vs the design's wording: a lying client can place an
oversized object in *staging* (bounded by the 1-day lifecycle + platform
throttling — the T-D2/TM-4 class, already accepted), where the design's
wording implies S3 would reject it at PUT time.

**Fix guidance (posted m-2385).** Wording-only correction in the four
design locations + the TM-1 resolution sentence: Content-Type pinned via
the signature; size enforced at confirm by HEAD re-check (stored size
wins) with the staging-lifecycle backstop. No code change. This is the
same "claim must match the mechanism" principle the TM-1 resolution
itself established.

## 3. Threat-model mitigations verified against the delivered code

| Required mitigation | Verified? | Evidence |
|---|---|---|
| **TM-1** uploadId containment = unguessable server-issued UUIDv4 + same-project `manageProjectData` + pinned conditions | **Yes (with SR-PD-2 wording caveat)** | `uuid.uuid4()` at intent (documents.py:428); Cedar `manageProjectData` **before any S3 call** on both legs (documents.py:417-418, 464-465; fail-closed via `galaxy_common.policy.authorize`); `Content-Type` pinned via the presign `Params` (document_storage.py:120-124); size enforced at confirm by HEAD (documents.py:482-483) — the "size condition" leg is the SR-PD-2 wording gap, the property holds. No server-side uploadId→principal binding exists — **as the d4d788cf resolution pinned** (option (a) rejected as disproportionate; design.md:1254-1268). |
| **TM-2** contract maxLength caps + Pydantic-boundary control-character rejection | **Yes** | Contract: `fileName` maxLength 255, `name` 500, `description` 2000 (project-management.yaml:7739-7934, 8012), note `text` 4000 (8298/8345). Pydantic mirrors: models.py:389-392 (caps), 412-422 + 437-447 (fields), `reject_control_characters` C0/C1 on `fileName` at **both** create boundaries (models.py:395-402, 424-427, 449-452). |
| **TM-3** SSM tightening caveat recorded + fail-closed policy path | **Yes** | Caveat in design › Configuration (design.md:1359-1366) **and** ADR-0023 › Consequences (0023:82-86, m-2283 fixed). Fail closed: `UploadPolicyReader.get()` raises `policy_unavailable()` (503 `PolicyUnavailable`) on a cold-start read failure (upload_policy.py:138-151); closed Pydantic parse — malformed = read failure (upload_policy.py:66-102, 141). Intent reads the policy **before** any presign (documents.py:420 precedes 428-432); confirm reads it **before** HEAD/copy/transaction (documents.py:467 precedes 473-479) — no presign, nothing stored, no outbox row on policy failure. |
| S3 grants scoped to exactly `project-documents/*` + `project-documents-staging/*` | **Yes** | Commit 184a1f99: Get/Put/Delete on each of the two new prefixes only; `project-reports/*` grant untouched; `ListBucket` on the bucket ARN **only** with `s3:prefix = project-documents-staging/*` condition; `ssm:GetParameter` on the exact parameter ARN; lifecycle rule scoped to the staging prefix only (finals + reports excluded); cdk-nag IAM5 acknowledgement extended verbatim. `npx cdk synth Galaxy-dev-ProjectManagement` re-run locally: **no cdk-nag violations** (devops reported `validateScope` SUCCESS at 184a1f99). CopyObject authorized by Get(source)+Put(destination) — no literal `s3:CopyObject` (m-2333, correctly resolved by devops). |
| `SecretLeakError` mapping never echoes the secret value or pattern | **Yes** | `domain.secret_pattern_content` names the offending **field only** (domain/__init__.py:713-740); `_secret_pattern_field` re-runs the guard field-by-field and returns the field name, never the value (documents.py:213-230); `SecretLeakError`'s own message carries no value (secrets.py:129-141); the 400 body cannot be used to probe the pattern list. Transaction rolled back — nothing stored, no outbox row (documents.py:576-585, notes.py:112-119). |
| Presigned-URL flow does not leak credentials | **Yes (leak-wise); SR-PD-1 breaks it functionally** | URLs appear only in response bodies; the handler logs **method + path only** (handler.py:283-287, I-8) and the 500 body is generic (handler.py:313-319); event payloads are metadata-only — no S3 URLs, no bytes (events.py:735); the download leg (`get_document_content`) carries **no** idempotency gateway, so no download URL is ever persisted; the intent offer stored in the idempotency table is the accepted T-I6 residual (dead after 15 min, principal-scoped). |
| AuthN on every route | **Yes** | Every document/note handler wired with `auth=auth_config()` (documents.py:1027-1082, notes.py:253-263); router dispatches all 15 routes (router.py:300-354); handler authenticates after parse, before the idempotency gateway (handler.py:273-281). |
| IDOR / Cedar scoping | **Yes** | Collections: `reads._authorize_collection()` before any query (documents.py:628, notes.py:163) + row-filtered project ids; items: per-item `readProjectData` via the item's project customer (documents.py:668-679, 775; notes.py:196-202); downloads presign **only after** the decision (documents.py:775 precedes 796); requirement config is unrestricted-admin-only in-domain (documents.py:840-847); note delete = Cedar first, then author-or-admin in-domain (notes.py:229-233); VP outage fails closed (delivered `authorize` mapping, pinned by the test stage's 503 legs). |
| Stored-type-wins MIME + RFC 5987 filename | **Yes** | Confirm re-HEADs: stored MIME checked against the allow-list, declared-vs-stored mismatch → 400, version row stores the **stored** MIME (documents.py:484-489, 557); `rfc5987_disposition` percent-encodes with `quote(file_name, safe="")` server-side (document_storage.py:84-90) — the value is a presigned-URL query parameter, not a response header. |
| Mass assignment / closed models | **Yes** | `_ClosedModel` (extra=forbid) on every create body; no PATCH endpoints on document/note/requirement; author always the verified JWT sub (`_actor()`, fail-closed 401 on missing principal — documents.py:174-184, notes.py:127-139). |
| SSRF / callback spoofing / prompt injection / agent overreach | **N/A — verified absent** | No caller-supplied URL fetched (the only outbound URLs are server-generated presigned S3 URLs + the fixed product-ordering endpoint); no callback endpoints (ADR-0029); no agents/MCP tools in this change; note text never sent to any agent. |
| Secrets in logs/events/step results | **Yes** | No new secrets; no durable steps; SSM parameter is non-secret configuration; `RedactionFilter` masks sensitive attributes/messages on every log record (secrets.py:144-184); secret grep over the changed files: clean (only Secrets Manager **ARN** references — structural, no values). |
| DLQ/event replay safety | **Yes** | Four events ride the existing outbox/sweeper/hub path; consumers dedupe on `data.eventId`; commands carry principal-scoped `Idempotency-Key`; rejected operations publish nothing (transaction never commits). |
| Frontend carry-forwards | **Yes** | Portal diff (a2c318af): `dangerouslySetInnerHTML` and `localStorage` appear **only in comments asserting their absence** (grep-verified across apps/project-portal + packages/ui-kit); tokens in memory only (main.tsx/AuthProvider/cognito.ts headers); note text rendered as escaped React text nodes; downloads carry `Content-Disposition: attachment`. |
| Dependency audits | **Yes** | `npm audit --omit=dev`: 0 vulnerabilities. `pip-audit` over the project-management environment: no known vulnerabilities (workspace-local packages not on PyPI — expected). |

## 4. Board obligations

- Threads addressed to security-reviewer before starting: m-2344 (answered,
  m-2348), m-2109 (answered, m-2129) — both already replied in prior
  sessions; my two raised threads m-2355 (SEC-1) / m-2356 (SEC-2) verified
  in code (commits a6377a65, 6e725a20) and **closed** as raiser.
- Findings posted: **m-2384** (SR-PD-1, major, @backend-developer),
  **m-2385** (SR-PD-2, minor, @technical-designer). Both must be fixed and
  verified in-thread before this review returns PASS.

## 5. Re-verification plan (after the fixes land)

1. SR-PD-1: re-run the empirical guard test with a realistic presigned URL
   (passes) + a genuine secret in the same body (still raises); re-run the
   project-management suites; confirm the intent handler's duplicate
   replay still returns the original offer.
2. SR-PD-2: re-read the five design locations; confirm the wording matches
   the delivered mechanism.