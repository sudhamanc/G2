# Security Review — add-project-reporting-and-appointments (roadmap #7)

**Stage:** review-security (code mode — FULL STRIDE verification of the pre-build lean
threat sketch R1–R13 against the delivered implementation) · **Reviewer:** security-reviewer
· **Date:** 2026-12-09 · **Branch:** `change/add-project-reporting-and-appointments`

**Inputs:** `factory/threat-model.md` (lean sketch R1–R13), `design.md` (§7 Security/IAM,
D5/D6/D7), the delivered code under `services/project-management/src/project_management/`
and `infra/lib/project-management-stack.ts`, the test-stage security suite
(`tests/security/test_project_reporting_security.py`, `services/project-management/tests/`),
`factory/test-report.md` (audit posture).

**Scope:** backend + infra only — this change touches no `apps/`, no `agents/`, no
`packages/ui-kit` code (verified by `git diff --stat` over the change's commits).

---

## 1. Verdict

**PASS.** Every row of the pre-build threat sketch (R1–R13) is verified against the
delivered implementation with file:line evidence below. **No findings** (no blockers,
majors or minors). The one pre-build gap the sketch carried — R1 command-queue producer
trust — is closed on both halves (CDK restriction + consumer fail-closed) and pinned by
tests. Standard checks (authn on every route, parameterized SQL, no `eval`/`exec`,
secrets grep, dependency audits, `cdk synth` + cdk-nag) are clean.

Board: no open threads were addressed to security-reviewer at start
(`threads --open --to security-reviewer` → none); no findings to post.

---

## 2. Threat-sketch rows — verification with file:line evidence

### R1 — Command-queue producer trust (major — the sketch's one carried gap) — VERIFIED

**CDK half (producer restriction):**
- `infra/lib/project-management-stack.ts:640-661` — the command queue (`ProjectCommandQueue`)
  gets **NO `sqs:SendMessage` grant**: no resource-policy ALLOW statement at all, only the
  SSL-only DENY (`aws:SecureTransport=false`, lines 653-661). The comment (640-651) states
  the party-account T-12 pattern: "NO `sqs:SendMessage` grant is made here — the queue is
  IAM-only and SendMessage is granted ONLY from scoped grants (never wildcarded), so no
  user-facing or cross-service principal can produce." No user-facing or cross-service
  write exists; trusted internal producers add scoped grants when they land.
- The command consumer gets **consume-only** verbs: `grantConsumeMessages` on queue + DLQ
  (lines 761-762) — ReceiveMessage/DeleteMessage, never SendMessage.
- The command DLQ (lines 623-626) is written only by SQS's own redrive; the SQS4
  acknowledgment (lines 828-834) documents that no external principal can reach it.
- Pinned: `tests/security/test_project_reporting_security.py:517-537`
  (`test_b_queue_policy_restricts_send_message_from_task_7_1` — asserts the stack text
  carries no ALLOW SendMessage grant on the command section; regression guard) plus the
  jest stack test in `infra/test/project-management-stack.test.ts` ("R1: NO
  sqs:SendMessage grant…").

**Consumer half (fail closed):**
- Closed envelope: `models.py:347-361` (`CommandEnvelope`, `extra="forbid"` via
  `_ClosedModel`, `principal: CommandPrincipal` **required**, `sub` min_length=1,
  `idempotencyKey` required); `models.py:337-344` (`CommandPrincipal`).
- `commands.py:116-134` (`parse_envelope`) — non-object body, unknown `command`
  (closed `CommandName` literal, `models.py:334`), absent/malformed `principal` or
  missing `idempotencyKey` → permanent 400-class reject, **never executed**.
- `command_consumer.py:93-118` — permanent rejects are logged + acked (`continue`,
  no batch-item failure); only transient failures redeliver → DLQ after 5
  (`command_consumer.py:119-137`; DLQ `maxReceiveCount: 5`, stack line 637).
- Trust invariant stated in code: `commands.py:26-34` (module docstring) and
  `commands.py:76-85` (`TRUST_INVARIANT`); **pinned with a test**:
  `services/project-management/tests/test_commands.py:167-186`
  (`test_trust_invariant_is_pinned` — absent principal → acked, zero appointments
  created) and `tests/security/test_project_reporting_security.py:417-502`
  (absent/malformed principal, unknown command, malformed JSON body — all permanent,
  never executed; `test_b_trust_invariant_pinned_in_commands_module`).

**Note (accepted, not a finding):** with no resource-policy ALLOW, the account's IAM
principals holding `sqs:SendMessage` (e.g. the deployer's credentials) can still send —
these are trusted internal principals by definition; the requirement "no user-facing or
cross-service write" is met.

### R2 / R8 — IDOR / cross-customer leakage (major) — VERIFIED

Per-item Cedar decision on **all 9 new operations**:

| Operation | Decision site (file:line) |
|---|---|
| `GET /appointment` (list) | `reads.py:726-729` — one collection decision + PM row-filter (`_subresource_project_ids`, `reads.py:329-355`) |
| `POST /appointment` | `appointments.py:373-374` — probe resolves the project's `customer_external_id`, then `_authorize_manage` (`appointments.py:312-322`, `manageProjectData`) |
| `GET /appointment/{id}` | `reads.py:757-766` — resolves the appointment's project customer, then `authorize_item` |
| `PATCH /appointment/{id}` | `appointments.py:459-467` — same per-item `manageProjectData` decision |
| `GET /customerProject/{id}/jeopardySummary` | `reads.py:778-785` — decision **before** any aggregation query |
| `GET /statusReport` (list) | `reads.py:820-823` — collection decision + row-filter |
| `GET /statusReport/{id}` | `reads.py:848-857` — per-item decision via the report's project |
| `POST /statusReport` (generate) | `reports.py:360-367` — project exists (404) then decision **before** any read/aggregation |
| `POST /statusReport/{id}/export` | `reports.py:424-431` — decision **before** render and presign |

- PM row-filter (ICA-09): `reads.py:239-294` (`row_filter_applies`, `assigned_customers`
  from `identity_customer_assignment` at decision time, `_reject_unassigned_filter` → 403
  with no data), `reads.py:329-355` (sub-resource filter; unknown project and unassigned
  customer both 403 — existence not confirmed).
- VP-unavailable → 503 fail closed: `packages/py-common/src/galaxy_common/policy.py:222-224,
  299, 340` (`DOWNSTREAM_UNAVAILABLE` / `PolicyServiceUnavailable`, no retry).
- Tests: `tests/security/test_project_reporting_security.py:263-415` (assigned PM allowed
  all nine; unassigned PM 403 no data on all nine; VP unavailable 503 on all nine),
  `services/project-management/tests/test_appointment_commands.py:187, 216, 433`,
  `test_report_commands.py:272, 292, 351`, contract suite
  `tests/contract/test_project_management_contract.py` (401 on all 25 ops, 403/503 on the
  nine new ones).
- R8 scoping-before-aggregation: `reports.py:109-114` (`_scoped` re-asserts the project
  scoping as defence in depth on every aggregation input), `reports.py:141-142, 207,
  224, 263-264`; jeopardy roll-up queries are project-scoped
  (`repository.jeopardy_rollup_inputs`, `repository.py:1548`).

### R3 / R4 — Mass assignment + created_by sourcing / state-machine bypass (major) — VERIFIED

- Closed patchable set: `models.py:187-205` (`AppointmentPatch`, `extra="forbid"`, exactly
  `{category, description, validFor, relatedParty, relatedPlace, relatedEntity, status}`);
  `appointments.py:115-125` (`APPOINTMENT_PATCHABLE`) + `appointments.py:244-249`
  (`validate_patch_keys` names the offender → 400). `customerProjectId`/`siteId`/
  `created_by` are non-patchable → 400. Create payload closed with **no `status`**
  (`models.py:170-184`; re-asserted `appointments.py:226-227`); status pinned
  `initialized` in SQL (`repository.py:1194-1205`).
- `created_by` / `transitions[].by` from the **verified JWT sub**, never the body:
  `appointments.py:297-309` (`_actor` → `current_caller().subject`, fail-closed 401),
  used at `appointments.py:377, 382-389, 407` (create) and `appointments.py:567-573`
  (transition entry); `reports.py:320-331, 370, 391`. Async path rebuilds the caller from
  the envelope principal under the R1 invariant (`commands.py:239-245`).
- State machine validated **inside** the DSQL transaction: `appointments.py:469-475`
  (`plan_appointment_patch` against the committed row inside `work()`), reschedule gate
  before transition gate (`appointments.py:188-194`, ADR-0018), terminal states reject any
  patch (`appointments.py:181-186`), guarded SQL `AND status = %s` with concurrent-move
  re-validation (`repository.py:1230-1276, 1279-1333`; `appointments.py:547-560, 582-592`),
  OCC whole-transaction retry re-validates.
- Rejected transition commits **and publishes nothing**: the outbox row is written only
  inside the successful transaction (`appointments.py:594-596`; `events.py:480-490`).
- Tests: `test_appointment_commands.py:250-468` (reschedule-before-confirmation,
  reschedule-after-confirmation refused, disallowed transition, terminal rejects any
  patch, mass assignment 400), `tests/security/test_project_reporting_security.py:547-616`
  (non-patchable key 400 naming it, create with unknown key/status 400,
  `test_c_created_by_never_from_client_input`).

### R5 / R6 — Presigned URL + S3 key hygiene (major/minor) — VERIFIED

- Server-generated key from UUID-validated ids: `reports.py:317` (`_EXPORT_KEY_PREFIX =
  "project-reports"`), `reports.py:433-442` — both ids UUID-validated **before** key
  construction (`project-reports/{projectId}/{reportId}.pdf`); a non-UUID server-side id
  is a contained 500, never a key from unvalidated input. No caller-supplied filename or
  path component anywhere. Async `patchAppointment` id is UUID-validated at parse
  (`commands.py:197-204`).
- 15-min TTL: `config.py:78+` (`REPORT_DOWNLOAD_TTL_SECONDS` default 900), stack line 146
  (`'900'`), single-object presign (`reports.py:453-455`).
- URL generated **only after** the Cedar decision (`reports.py:430-431` precede
  `453-455`) and appears **only in the response body** (`reports.py:468-476`); the export
  path logs nothing containing the URL (no logger call in the export handler; grep over
  `src/` shows `downloadUrl` only in the model + response construction).
- Router role S3 grant scoped to the prefix: stack lines 457-460
  (`s3:PutObject`/`s3:GetObject` on `${bucket}/project-reports/*` only); command consumer
  has **no S3 grant** (stack lines 750-752, D9). Bucket: SSE, `BLOCK_ALL`, TLS-only deny
  (stack lines 333-354).
- Tests: `test_report_commands.py:339` (crafted id never reaches key construction),
  `:385` (presigned URL never appears in logs), `tests/security/test_project_reporting_security.py:618,
  638` (URL absent from logs; absent from events and outbox).

### R7 / R11 — PDF renderer + unbounded payloads (minor) — VERIFIED

- Plain-text APIs only: `pdf.py:92-112, 129-204` — every string written via
  `multi_cell`/`cell`; `write_html` appears **nowhere** in code (grep: docstring only,
  `pdf.py:10`). Markup sequences render as inert literal text.
- Control-char stripping: `pdf.py:55-82` (`sanitize_text` — C0/C1/DEL stripped, `\n` kept,
  `\t` → space, non-latin-1 replaced deterministically); applied to every rendered value
  (`pdf.py:85-89`).
- Length caps at the Pydantic boundary (contract declares none): `models.py:83-87`
  (description 2000, category 128, participant name 200 / role 128, place name 200),
  applied at `models.py:115-116, 123, 158-159, 179-180, 199-200, 282`.
- Contained errors: `pdf.py:207-211` (`PdfRenderError`, no internal detail — the original
  exception never escapes).
- Paging bounded: `reads.py:121-145` (`parse_paging`, limit max rejected with 400 — no
  silent clamping), totals headers `reads.py:148-150`; site read bounded
  (`appointments.py:283`); report generation stays a bounded synchronous op (D9).
- Tests: `services/project-management/tests/test_pdf.py`,
  `tests/security/test_project_reporting_security.py:676-751` (content injection renders
  inert; length caps enforced; participant/place caps).

### R9 — Async consumer bypassing authorization (major) — VERIFIED

- The consumer invokes the **same** handlers (`commands.py:91-107` — the same core
  functions the router wraps) and the **same Cedar decision** runs inside them on every
  message (`commands.py:18-20, 236-238`; no internal-command shortcut — the handler
  authorizes internally via `_authorize_manage`/`authorize_item`).
- The command consumer role carries `verifiedpermissions:IsAuthorized` on the policy
  store's actual ARN (stack lines 714-720) and the VP store id env (line 689).
- Denied command = permanent outcome (logged + acked): `command_consumer.py:100-118` +
  `domain.is_permanent` classification (`test_commands.py:365-372`); transient →
  batch-item failure → DLQ after 5.
- No response queue (`commands.py:22-24`); results observable only through the authorized
  API.
- Tests: `test_commands.py:194-240` (VP called on every message; unassigned principal
  permanently rejected — no appointment, no event), `test_commands.py:375-422` (stale
  command acked permanent 409, no retry storm),
  `tests/security/test_project_reporting_security.py:478-500` (valid command processed
  under deployed Cedar semantics).

### R10 / R13 — Secrets/PII in events and logs (minor) — VERIFIED

- `assert_no_secrets` runs on every outbox envelope before the row write:
  `events.py:465-477` (writer guard) → `packages/py-common/src/galaxy_common/events.py:291`
  → `packages/py-common/src/galaxy_common/secrets.py:201`. Participant names are display
  strings; no presigned URL or credential rides any payload (test
  `tests/security/test_project_reporting_security.py:638`).
- Idempotency response bodies/headers also pass `assert_no_secrets`
  (`galaxy_common/idempotency.py:354-366`).
- No new secret/SSM parameter (stack lines 62-63; M2M secret stays Secrets Manager-only,
  scoped grant `galaxy/dev/project-management/m2m-client-secret*`, stack lines 446-451).
- **Secrets grep** (`git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]"` over
  `services/project-management/src` + the stack): clean — the only hit is a token
  *presence check* (`m2m.py:97`), no hardcoded value.
- Powertools structured logs carry ids/outcomes, never credentials or URLs
  (`command_consumer.py:105-115, 122-132, 138-147`).

### R12 — DLQ replay / redelivery double-effect (major) — VERIFIED

- `Idempotency-Key` required on every command: REST handlers
  `IdempotencySpec(required=True)` (`appointments.py:608-619`, `reports.py:484-489`);
  async envelope `idempotencyKey` required (`models.py:359`; missing → permanent reject,
  `test_commands.py:133-140`).
- Shared principal-scoped gateway: `commands.py:249-288` — the same handler names as the
  REST router (`commands.py:87-107`), the same persistence table, duplicate pre-check
  returns the original result (`commands.py:269-284`); a failed command does not consume
  its key (`commands.py:137-141`).
- Duplicate/redelivered command effect-free: `test_commands.py:268-286` (second run →
  `duplicate`, one row, one event), `tests/security/test_project_reporting_security.py:753-769`.
- Stale command's rejected transition = permanent 409, acked, never retried into a double
  effect: in-transaction state machine (`appointments.py:469-475`) +
  `test_commands.py:375-422`, `tests/security/...:771-809`.
- Export is effect-free: conditional `export_key` set (`reports.py:458-466`); outbox
  double-publish effect-free (conditional mark + consumer dedupe on eventId,
  `events.py:498-537`).

---

## 3. Standard checks (AGENTS.md §8.6 / review checklist)

| Check | Result | Evidence |
|---|---|---|
| Authn on every route | **PASS** | Every per-route handler is a `tmf_handler` with `auth=auth_config()` (required-by-default, TM-02); the router answers only unmatched routes with a data-less 404 (`router.py:56-59, 194-221`). Contract test: TMF 401 on all 25 operations. |
| Authorization / least-privilege IAM | **PASS** | Cedar per operation (table above); command consumer role scoped: DSQL connect, `IsAuthorized`, 5 idempotency verbs on the shared table, scoped M2M secret path, consume-only SQS, **no S3** (stack lines 706-762). Router role's only new grant: `project-reports/*` prefix (457-460). |
| `cdk synth` + cdk-nag | **PASS** | `AWS_PROFILE=aws-toolkit npx cdk synth Galaxy-dev-ProjectManagement` → exit 0; `cdk-nag` v3 `AwsSolutionsChecks` registered as policy-validation plugin (`infra/bin/galaxy.ts:3, 54`); all suppressions carry written reasons (stack lines 795-909: APIG4 handler-side auth, SQS4 internal DLQs, S1 dev showcase bucket, L1 Python 3.13, IAM4/IAM5 scoped wildcards). |
| Input validation at boundaries | **PASS** | Closed Pydantic models everywhere (`models.py`), UUID-validated path/payload ids before any query (`reads.py:110-118`, `commands.py:197-204`), paging/filter/fields validation with 400-on-violation (`reads.py:121-206`). |
| Parameterized SQL only | **PASS** | `%s` placeholders throughout `repository.py`; the only f-string-built SQL fragments (`repository.py:243`) interpolate server-side constants (`select_sql`/`where_sql`/`order_by` are internal literals); transition timestamp columns come from a server-side allow-list keyed on `to_status` (`repository.py:1279-1319`). No f-string/concat with caller data. |
| No `eval`/`exec`; safe deserialization | **PASS** | grep clean over `src/`; JSON parsed via `json.loads` + closed Pydantic models; no pickle/yaml-load. |
| Secrets | **PASS** | Secrets Manager references only; grep clean (§2 R13); presigned URLs never logged/evented; no model API keys in this change (no agents). |
| Dependencies | **PASS** | `uv run --with pip-audit pip-audit` → no known vulnerabilities (only internal `galaxy-*` workspace members skipped — not on PyPI, expected); the new `fpdf2>=2.9.0,<3` pin audited clean. `npm audit --omit=dev` → **0 vulnerabilities**. The full `npm audit` 22 findings are pre-existing dev/build tooling (verified against the merge-base lockfile in `factory/test-report.md`), tracked as board red-flag **m-0941** (owner devops-engineer) — not introduced by this change, no runtime surface. |
| Frontend | **N/A** | No `apps/` or `packages/ui-kit` changes in this change. |
| Agents / MCP tools | **N/A** | No agent changes (project-status agent is #13). Forward note carried from the sketch: these contracts become the #13 tool surface — keep TMF-conformant, treat tool output as untrusted, confirm side-effecting tools. |
| SSRF / callbacks | **N/A** | No caller-supplied URL fetch; base URLs are stack-fixed env (`config.py:58-77`); no inbound callbacks in this change. |

---

## 4. Findings

**None.** No blocker, major or minor findings. No board messages posted (nothing to
address; no open threads were addressed to security-reviewer).

Observations recorded for the record (accepted, not findings):
1. The command queue's SendMessage restriction is "no grant at all" (account-internal IAM
   principals such as the deployer can send until trusted producers add scoped grants) —
   this meets the sketch's requirement ("no user-facing or cross-service write") and is
   the documented party-account T-12 pattern (`project-management-stack.ts:640-651`).
2. The command DLQ carries no SSL-only deny statement (SQS4 acknowledged,
   `project-management-stack.ts:828-834`) — it is internal: only SQS redrive writes it.

---

## 5. Threat-model mitigations verified (summary)

| Row | Mitigation | Verified |
|---|---|---|
| R1 | Queue SendMessage restricted (no grant) + consumer fail-closed + invariant pinned + Cedar on every message | **yes** |
| R2 | Per-item Cedar all 9 ops + ICA-09 row-filter + 403 no data + 503 fail closed | **yes** |
| R3 | Closed patch set + non-patchable scoping keys + created_by/transitions.by from verified JWT sub | **yes** |
| R4 | In-transaction state machine + reschedule gate + terminal rejection + guarded SQL + nothing publishes on reject | **yes** |
| R5 | 15-min TTL, decision-before-presign, URL only in response body, never logged/evented, prefix-scoped IAM | **yes** |
| R6 | Server-generated UUID-validated key; crafted ids never reach key construction | **yes** |
| R7 | Plain-text APIs only (no write_html), control-char stripping, contained errors | **yes** |
| R8 | Scoping decision before any aggregation + `_scoped` defence in depth | **yes** |
| R9 | Same handler + same Cedar decision on every async message; no shortcut | **yes** |
| R10 | assert_no_secrets on every outbox envelope; no credentials/URLs in payloads | **yes** |
| R11 | Paging caps + string-length caps at the boundary | **yes** |
| R12 | Required idempotency keys (both entries), shared principal-scoped gateway, in-txn state machine, effect-free export/outbox | **yes** |
| R13 | No new secret; Secrets Manager only; grep clean; logs carry ids only | **yes** |
