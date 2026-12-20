# Code review: add-project-documents-and-notes

Verdict: **CHANGES_REQUESTED**
Reviewer: code-reviewer · git ed11b369 (review base) · 2026-12-19
Scope: the project-documents build + test — backend `aef279c4`, frontend
`a2c318af`, devops `184a1f99`, the lld-2 `SecretLeakError` mapping `43600af7`
and the contract caps `d4d788cf`; the test-stage artifacts of board m-2370
(harness, contract/integration/e2e suites, test-report). Reviewed against
`design.md`, the contracts and AGENTS.md §8. The security half of the review
gate runs in parallel (security-reviewer) and is not duplicated here.

## Summary

The delivered implementation is, on the whole, high quality and faithful to
the design: the two-step presigned upload (intent → PUT → confirm) with
server-generated UUID keys, Cedar-before-S3 fail-closed ordering, the
same-transaction outbox with exactly-one-event-per-commit, the
`SecretLeakError` → 400 `SecretPatternContent` mapping (field-only message,
no value/pattern echo, no outbox row on rejection), the TM-2 contract caps
mirrored at the Pydantic boundary, prefix-scoped IAM grants with the
acknowledgement extended verbatim, and a test suite whose pins are sensitive
and whose fakes faithfully model the real behavior. One **major** finding
blocks: the CDK-managed `document-policy` SSM parameter will be silently
reset to its declared defaults on every future stack redeploy, contradicting
the design's explicit "operations edit it in place — no deployment" promise.
Five minors and one nit are listed for follow-up.

## Findings

### RC-PD-1 — major — SSM `document-policy` parameter is drift-reset on every redeploy

- **File:** `infra/lib/project-management-stack.ts:495` (`DocumentPolicyParameter`)
- **Owner:** devops-engineer
- **Problem:** the upload policy is seeded as a CDK-managed
  `ssm.StringParameter` with a fixed `stringValue`. CDK corrects drift on
  every `cdk deploy`: the next deployment of the project-management stack
  (which the roadmap makes routine — add-pm-assignment-and-checklists and
  others redeploy this stack) will silently revert any policy operations
  edited in place back to the declared defaults.
- **Why it matters:** the design (› Configuration / D4, ADR-0023) and the
  spec's "configuration change takes effect without a deployment" scenario
  promise that operations can change the policy in place with no deployment.
  The delivery mechanism contradicts that promise the first time the stack is
  redeployed after an ops edit — a restriction rollout (e.g. a removed MIME
  type after an incident) would be silently rolled back, and the failure is
  invisible (no error, no log). This is the first CDK-managed SSM parameter
  in the repository, so there is no existing precedent or runbook guidance to
  fall back on.
- **Suggested fix:** give the parameter seed-once semantics — e.g. seed it
  through a create-only custom resource / bootstrap step (`put-parameter`
  without `--overwrite`, or a condition on absence) instead of a template-
  managed value, or drop the value from the template and seed it from the
  deploy runbook. If the team instead accepts the reset-on-deploy behavior,
  record the caveat in design › Configuration and the deploy runbook and add
  an infra test pinning the accepted behavior. Either way, the design's
  promise and the mechanism must agree.
- **Board:** red-flag posted to devops-engineer (this review).

### RC-PD-2 — minor — design claims a `content-length-range` presigned-PUT condition that cannot exist

- **File:** `openspec/changes/add-project-documents-and-notes/design.md` › S3 details (D4 item 4: "presign conditions = pinned `Content-Type` + `content-length-range: 0..max`") and the sequence-diagram note ("PUT then lies about size → S3 content-length-range rejects")
- **Owner:** technical-designer
- **Problem:** a presigned **PUT** URL cannot carry the S3
  `content-length-range` condition — that is a POST-object-policy feature.
  The delivered code documents this accurately (`document_storage.py` module
  docstring) and enforces the size bound instead at intent (declared
  `sizeBytes`) and at confirm (S3-`HEAD` of the stored object →
  `FileTooLarge`), which is equivalent-or-stronger and fully tested
  (`test_file_too_large_is_400_at_intent_and_confirm`).
- **Why it matters:** the design text describes a mechanism that does not
  exist and cannot be built; a future reader (or agent) implementing from the
  design would chase an impossible condition. The code is right; the design
  is wrong.
- **Suggested fix:** correct design › S3 details and the diagram note to the
  delivered mechanism (declared-size check at intent, stored-size `HEAD`
  check at confirm; `Content-Type` pinned via the signature). No code change.

### RC-PD-3 — minor — design's "one batched M2M call per status query" read-forward is not what was delivered

- **File:** `openspec/changes/add-project-documents-and-notes/design.md` › D6 (Read-forward: "one batched M2M call per status query (`fields=`-limited)") vs `services/project-management/src/project_management/documents.py:282` (`fetch_delivered_spec_refs`)
- **Owner:** technical-designer
- **Problem:** the delivered `OrderClient` has no batch endpoint, so
  `fetch_delivered_spec_refs` makes **one `get_order` call per active order**
  (the docstring acknowledges this). The design's batched-call claim is not
  implementable as written.
- **Why it matters:** the call count is bounded by the project's order count
  (acceptable for the showcase), but the design overstates the delivery and
  the N-call pattern is a latent cost/latency item if a project ever carries
  many orders. The deviation should be recorded, not silently absorbed.
- **Suggested fix:** correct design › D6 to the delivered per-order read
  (bounded by the project's active-order count, fail-closed 503 on any
  failure), or file a follow-up to extend `OrderClient` with a batch/`fields=`
  query if the cost ever matters. No code change required now.

### RC-PD-4 — minor — upload dialog caps `name` at 255 chars; the contract and model allow 500

- **File:** `apps/project-portal/src/components/documents/UploadDialog.tsx:263` (`maxLength={255}`)
- **Owner:** frontend-developer
- **Problem:** the name input's `maxLength` is 255, but the contract
  (`DocumentCreate.name` / `DocumentUploadIntentCreate.name`, d4d788cf) and
  the Pydantic model (`DOCUMENT_NAME_MAX_LEN = 500`) both allow 500. (255 is
  the **fileName** cap, not the name cap.)
- **Why it matters:** a project manager cannot enter a 256–500-character
  document name in the UI even though the API accepts it — the client is
  stricter than the server for no stated reason.
- **Suggested fix:** `maxLength={500}` on the name input (keep 2000 on
  description, which already matches).

### RC-PD-5 — minor — a 503 service failure renders as "Access refused" in the upload dialog

- **File:** `apps/project-portal/src/components/documents/UploadDialog.tsx:166` (`toFailure`: `err.status === 403 || err.status === 503` → access-refused)
- **Owner:** frontend-developer
- **Problem:** every 503 is mapped to "Access refused — you may not upload
  documents here." But the fail-closed 503s on this path are
  `PolicyUnavailable` / `PolicyServiceUnavailable` / `UpstreamUnavailable` —
  transient **server-side** failures, not access denials. Only the 403 (and
  the Cedar 403) is an access refusal.
- **Why it matters:** a transient policy/Cedar outage tells the user they lack
  permission (misleading, and it suppresses the retry affordance the dialog
  otherwise offers), which will generate avoidable support noise during an
  outage.
- **Suggested fix:** branch on status — 403 → access-refused; 503 → a
  "service temporarily unavailable — retry" message that keeps the retry
  button. (The 403/503 Cedar shapes are already distinct server-side.)

### RC-PD-6 — nit — the live `DocumentCreateEvent` cache patch prepends, but the list is oldest-first

- **File:** `apps/project-portal/src/lib/events/invalidation.ts:184` (`patchEventCache` documentCreate prepends `[document, ...list]`)
- **Owner:** frontend-developer
- **Problem:** the documents list is served `created_at` **ascending**
  (oldest first, `repository.list_documents` order_by), but the live patch
  prepends the new document to the **top**. Until the ≤30 s fallback poll
  reorders it, the freshly-patched row sits out of order. (The notes patch is
  correct — notes are newest-first.)
- **Why it matters:** cosmetic only; the fallback poll reconciles within 30 s
  and the row is correct either way.
- **Suggested fix:** append (`[...list, document]`) for the documents list to
  match the server order, or sort the rows client-side.

## What was done well

- **Durable/DSQL discipline:** parameterized SQL throughout; the OCC version
  bump is a guarded `UPDATE … WHERE current_version = %s` with a rowcount
  check raising a genuine `SerializationFailure` for whole-transaction retry;
  the version-row `UNIQUE (document_id, version)` is a real second invariant
  layer; the lost-race integration test drives the actual
  UniqueViolation → rollback → OCC-retry path and asserts exactly one header
  and versions 1+2 (a sensitive pin, not a tautology).
- **Fail-closed ordering:** Cedar decision strictly before any S3 call (no
  presigned URL before the decision — asserted in the integration suite);
  the policy reader serves last-known-good on a warm failure and refuses
  503 `PolicyUnavailable` cold; a malformed parameter is a read failure, so a
  typo can never widen restrictions.
- **Secret hygiene:** the `SecretLeakError` → 400 `SecretPatternContent`
  mapping names the offending **field only** — never the value, never the
  pattern — and the tests assert the secret value is absent from the whole
  response body; the transaction rolls back so nothing is stored and no
  outbox row is written on rejection (asserted).
- **Outbox correctness:** exactly one row per committed confirm/note command
  in the same transaction; zero rows and zero events on every rejection path
  (oversized confirm, secret-pattern note, refused delete) — asserted.
- **Key safety:** every S3 key component is a validated UUID; no
  caller-supplied path component reaches S3; the RFC 5987 disposition is
  server-side encoded.
- **IAM:** grants scoped to exactly the two new prefixes (plus the
  prefix-conditioned ListBucket), the delivered `project-reports/*` grant
  untouched, the cdk-nag acknowledgement extended verbatim with the same
  rationale, and the SSM read scoped to the exact parameter ARN.
- **UI:** the Modal is a proper Radix dialog (focus trap, Escape, aria
  labelling); the GapIndicator conveys state by icon + label + `data-state`,
  never color alone; note text is rendered as escaped React text nodes
  (stored-XSS safe); the upload state machine never closes mid-leg and every
  leg is retryable.
- **Tests:** the harness fakes faithfully model the real seams (the
  `ClientError` 404 code the storage client branches on, the presign
  signature, the `CopySource` shape), the policy-reader reset prevents a
  scripted SSM failure leaking across tests, and the operation-count pin
  (72) plus the per-operation isolation keep the shared harness honest.

## Verdict rationale

One major finding (RC-PD-1) blocks: the deploy-free policy promise is
contradicted by the CDK-managed parameter value, and the fix is cheap and
well-understood. The minors (RC-PD-2..5) and the nit (RC-PD-6) are listed for
follow-up and do not block on their own.

```handoff
status: CHANGES_REQUESTED
change: add-project-documents-and-notes
stage: review-code
agent: code-reviewer
summary: The project-documents build is faithful to the design and well-tested — versioned S3 flow, fail-closed Cedar/policy ordering, same-transaction outbox, field-only SecretPatternContent mapping, prefix-scoped IAM grants, and sensitive test pins with faithful fakes. One major finding blocks: the CDK-managed document-policy SSM parameter is drift-reset to its declared defaults on every stack redeploy, silently breaking the design's "edit in place, no deployment" promise. Five minors and one nit are listed for follow-up. m-2370 answered in-thread; findings posted to their owners on the board.
artifacts:
  - openspec/changes/add-project-documents-and-notes/factory/review-code.md
issues:
  - id: review-code-1
    severity: major
    owner: devops-engineer
    detail: RC-PD-1 — infra/lib/project-management-stack.ts:495 seeds the document-policy SSM parameter as a CDK-managed StringParameter with a fixed stringValue; every future cdk deploy reverts ops' in-place edits to the declared defaults, contradicting design › Configuration (D4/ADR-0023) and the spec's change-without-deployment scenario. Give the parameter seed-once semantics (create-only custom resource / runbook seed) or record + test the accepted reset behavior.
  - id: review-code-2
    severity: minor
    owner: technical-designer
    detail: RC-PD-2 — design.md › S3 details (D4 item 4) + sequence note claim a content-length-range condition on the presigned PUT, which cannot exist (POST-policy feature); the code enforces the size bound at intent + confirm HEAD instead. Correct the design to the delivered mechanism.
  - id: review-code-3
    severity: minor
    owner: technical-designer
    detail: RC-PD-3 — design.md › D6 claims "one batched M2M call per status query", but the delivered OrderClient has no batch endpoint and fetch_delivered_spec_refs (documents.py:282) does one get_order per active order. Correct the design or file a batch-endpoint follow-up.
  - id: review-code-4
    severity: minor
    owner: frontend-developer
    detail: RC-PD-4 — UploadDialog.tsx:263 caps the name input at maxLength 255 while the contract and model allow 500 (255 is the fileName cap). Set maxLength={500}.
  - id: review-code-5
    severity: minor
    owner: frontend-developer
    detail: RC-PD-5 — UploadDialog.tsx:166 maps every 503 to "Access refused", conflating transient PolicyUnavailable/UpstreamUnavailable server failures with Cedar denials. Branch 403 (access refused) vs 503 (service unavailable — retry).
  - id: review-code-6
    severity: minor
    owner: frontend-developer
    detail: RC-PD-6 (nit) — invalidation.ts:184 prepends the live DocumentCreateEvent to a list the server serves oldest-first; the patched row sits out of order until the 30 s poll. Append or sort client-side.
questions: []
next: factory
```