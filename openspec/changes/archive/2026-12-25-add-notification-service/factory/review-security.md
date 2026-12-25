# Security review: add-notification-service (post-RC-1 contract-only re-review)

- **Stage:** review-security · **Reviewer:** security-reviewer · **Date:** 2026-12-25
- **Implementation digest:** `68ec3f9d44b7d89eee68971268f27ad7457fc81b0902199fa56e814e2dd35e62`
  (evidence digest verified identical before and after review; matches the assigned digest)
- **Test receipt:** `e36fc5cf-143f-45b8-8969-f1cee13e0dec:1`
- **Worktree:** `change/add-notification-service` @ `622d29e7` (delivered implementation carried uncommitted)
- **Inputs:** `factory/threat-model.md` (cycles 0–1), `specs/notifications/spec.md`, `design.md`,
  `contracts/openapi/notifications.yaml`, `contracts/openapi/simulators/email-capture.yaml`,
  `contracts/asyncapi/notifications.yaml`, `factory/test-report.md` (PASS, refreshed),
  `factory/review-code.md` (RC-1), the prior `factory/review-security.md` (post-cutover review at
  digest `102cc749…`, superseded by this re-review but its verified findings remain valid),
  `infra/lib/notifications-stack.ts`, `infra/test/notifications-stack.test.ts`,
  `services/notifications/src/**`, `simulators/email-capture/src/**`,
  `services/project-management/src/**`, `tests/security/**`.
- **Verdict: PASS** — no blocker, no major. The RC-1 contract-only change introduces no security
  issue; all prior threat-model controls remain intact on the current tree. Three non-blocking
  observations are carried forward (§6).

## 1. Scope of this re-review

The only change since the prior PASS (digest `102cc749…`, post-cutover re-review) is **RC-1**
(code-review major, owner `technical-designer`, board thread m-2810): two operation message
references in `contracts/asyncapi/notifications.yaml` were made channel-scoped. The test report
was refreshed for the new digest; **no runtime or application code changed** (verified by file
modification times, §3). This review therefore:

1. verifies the RC-1 contract diff introduces no security-relevant change;
2. confirms the tree carries no runtime/code change since the prior PASS;
3. re-runs the security-relevant checks fresh in this checkout at digest `68ec3f9d…`;
4. re-confirms the threat-model controls (V-1…V-7, TM-1…TM-7, Cedar fail-closed, SSRF-by-
   construction, secrets-in-Secrets-Manager, plain-text CR/LF-stripped email, post-commit dedup
   ordering, component-prefix check, cdk-nag clean).

## 2. RC-1 change review (`contracts/asyncapi/notifications.yaml`)

**Verified — two-line structural ref fix; no security semantics changed.**

- `git diff HEAD -- contracts/asyncapi/notifications.yaml` is exactly two lines (2 insertions,
  2 deletions):
  - `operations.publishNotificationCreate.messages[0]` (:119) →
    `#/channels/notificationCreate/messages/NotificationCreateEvent`
  - `operations.publishNotificationStateChange.messages[0]` (:135) →
    `#/channels/notificationStateChange/messages/NotificationStateChangeEvent`
- Both channel messages still `$ref` the unchanged component message definitions
  (`#/components/messages/NotificationCreateEvent` / `NotificationStateChangeEvent`); the
  payloads are unchanged.
- **Security-relevant contract elements are unchanged:**
  - both operations still declare `security: - $ref: "#/components/securitySchemes/cognitoBearer"`
    (M2M Cognito JWT, `publishEvent` Cedar-bound to `sourceComponent == "notifications"`);
  - `AnnouncedNotification` still has **no email field** (I-4 structural; declared `recipientUserId`,
    `channel`, `state`, `createdDate` etc., unchanged);
  - `AnnouncedNotificationStateChange` is still changed-fields-only (`id` + `state`/`readDate` or
    `deliveryState`/`lastError`, `minProperties: 2`), unchanged;
  - no new fields, no relaxed `required`, no new channel, server, or auth scheme;
    `event-hub` envelope invariants and dedup wording (`data.eventId`, correlation id) unchanged.
- `npx --yes @asyncapi/cli validate contracts/asyncapi/notifications.yaml` exits **0** (0 errors,
  0 warnings, 1 info — `asyncapi-latest-version` version note only). The fix restores contract
  lint compliance (AGENTS.md §8.1) without altering the announced-event trust boundary.

Result: **RC-1 introduces no security issue. No new attack surface, no auth/allowlist/schema
change.**

## 3. Freshness verification — no runtime/code change since prior PASS

- File modification times in this checkout: the newest runtime/infra/test source edits are
  `infra/lib/notifications-stack.ts`, `services/notifications/src/notifications/notify.py`,
  `test_sweep.py`, `test_notify.py`, `infra/test/notifications-stack.test.ts` at **15:17–15:19**
  (the m-2778/m-2779 fixes already verified in the prior PASS at 15:37). The files changed
  afterward are `contracts/asyncapi/notifications.yaml` (15:45), `factory/review-code.md` (15:44)
  and `factory/test-report.md` (16:07) — factory/contract artifacts only, no runtime or
  application code.
- Combined with the two-line contract diff (§2), this confirms the claim "no runtime/code
  changes since last PASS". The prior post-cutover review's verified findings (m-2757/m-2779
  least-privilege transport env + scoped capture-key grant, m-2778 lazy transport resolution,
  m-2758 project-management owner handling, m-2726 seed alignment) remain valid at this digest.

## 4. Threat-model controls re-verified on the current tree

| Control | Verified? | Evidence (current tree / fresh checks) |
|---|---|---|
| **V-1 / V-2** owner scoping — recipient is the verified token subject only; single-statement recipient WHERE | **Yes** | `tests/security/test_notifications_security.py` 19/19 passes (fresh); owner-keyed reads/mark-read, foreign id → indistinguishable 404 (unchanged from prior verified tree). |
| **V-3** log hygiene / generic TMF 500 | **Yes** | Security suite 19/19 fresh (`test_v3_failure_paths_leak_no_pii_or_content` + announced-payload no-email pin). |
| **V-4** gateway allowlist (one op) | **Carry-forward** | No `agents/` directory in this change; single read-only tool `GET /notification`, owner-scoped by construction; Cedar gates every other surface (roadmap #8/#13). |
| **V-5** cdk-nag clean + IAM least privilege | **Yes** | `cd infra && AWS_PROFILE=aws-toolkit npx cdk synth Galaxy-dev-Notifications` exit **0**, no `AwsSolutions`/cdk-nag/error lines; `npx jest test/notifications-stack.test.ts` **19/19** fresh (consumer no `sqs:SendMessage`/`events:PutEvents`/`IsAuthorized`; API invokes only the sweep function; capture-key grant scoped to two secret paths; sweep no SES; DbConnectAdmin holders unchanged). |
| **V-6** closed payloads + 404 indistinguishability | **Yes** | Contract suites **57/57** fresh (`tests/contract/test_notifications_contract.py` + `test_notifications_email_capture_contract.py`). |
| **V-7** capture API key handling | **Yes** | Unchanged from prior verified tree: `hmac.compare_digest` on all three capture ops, key from Secrets Manager only, never echoed; secret grep clean (fresh). |
| **TM-1** capture surface API-key auth | **Yes** | Unchanged; contract global `apiKeyAuth`; transport presents key from Secrets Manager. |
| **TM-2** post-commit dedup marker ordering | **Yes** | `consumer.py` read-first marker, post-commit best-effort write; security/unit tests green fresh; DSQL unique key authoritative. |
| **TM-3** checkpoints exempt from age retention | **Yes** | Retention unchanged; checkpoints excluded from age-based deletion. |
| **TM-4** rule-write audit | **Yes** | Field-names-only structured audit entry unchanged; security suite green. |
| **TM-5** plain-text email + CR/LF strip | **Yes** | `strip_crlf` on subject/to/from for both SES and capture transports; unchanged; transport tests green (inside 255 unit suite). |
| **TM-6** AppSync per-user subscription auth | **Consistent / carry-forward** | Publish-side-only, fail-open, not deployed; per-user subscription auth is a precondition of the owning UI change (m-1628/m-1630). |
| **TM-7** component-prefix check + DbConnect vs Admin | **Yes** | `consumer.py` `_QUEUE_LEGS` prefix check; runtime roles plain `DbConnect` on the dedicated cluster (jest pins). |
| **Cedar fail-closed** (rules + ops; command consumer same decision) | **Yes** | Security suite fresh: non-admin rule write 403, policy outage 503 fail-closed on both surfaces, user endpoints carry no policy call. |
| **SSRF / outbound destinations** | **Yes by construction** | Fixed env-config URLs only (hub publish/API, upstream APIs, capture URL validated absolute-https, AppSync optional); no rule/user/event-derived URL; RC-1 is contract-only (no new destination). |
| **Secrets only in Secrets Manager** | **Yes** | Fresh secret grep over `services/notifications/src`, `simulators/email-capture/src`, `infra/lib/notifications-stack.ts`, contracts: only secret-ARN references/identifiers, no values; M2M/capture/AppSync secrets are references only. |
| **Prompt-injection surfaces** | **Yes / carry-forward** | Templates pure substitution; notification content rendered as data; agent evals belong to roadmap #13 (V-4 carry-forward); RC-1 adds no model/tool surface. |
| **Callback verification / replay** | **N/A** | No inbound callbacks/webhooks in this component (threat model §2). |
| **Dependency audits** | **Yes** | `uvx pip-audit` (notifications + email-capture): no known vulnerabilities; `npm audit --omit=dev` (root, infra): 0 vulnerabilities — all fresh. |

## 5. Checks run (this assignment, this checkout)

| Check | Command | Result |
|---|---|---|
| Evidence digest (before) | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-notification-service` | `68ec3f9d44b7d89eee68971268f27ad7457fc81b0902199fa56e814e2dd35e62` → matches assigned |
| Evidence digest (after) | same command after review | `68ec3f9d…` (unchanged) → **PASS** |
| RC-1 contract diff | `git diff HEAD -- contracts/asyncapi/notifications.yaml` | 2 lines (channel-scoped message refs only) |
| AsyncAPI validation | `npx --yes @asyncapi/cli validate contracts/asyncapi/notifications.yaml` | **exit 0** — 0 errors, 0 warnings, 1 info (`asyncapi-latest-version`) |
| OpenSpec strict | `npx openspec validate add-notification-service --strict` | **valid** (exit 0) |
| Security suite | `uv run pytest -q tests/security/test_notifications_security.py` | **19 passed** (3 harness warnings) |
| Notifications unit suite | `cd services/notifications && uv run pytest -q` | **255 passed** (38 harness warnings) |
| Email-capture simulator suite | `cd simulators/email-capture && uv run pytest -q` | **22 passed** (1 warning) |
| Notifications contract suites | `uv run --with schemathesis pytest -q tests/contract/test_notifications_contract.py tests/contract/test_notifications_email_capture_contract.py` | **57 passed** (218 harness warnings) |
| Infra notifications stack tests | `cd infra && npx jest test/notifications-stack.test.ts` | **19 passed** |
| cdk-nag via synth | `cd infra && AWS_PROFILE=aws-toolkit npx cdk synth Galaxy-dev-Notifications` | **exit 0, no AwsSolutions/cdk-nag/error lines** |
| Python dependency audit | `uvx pip-audit` (notifications, email-capture) | **no known vulnerabilities** |
| npm production audit | `npm audit --omit=dev` (root, infra) | **0 vulnerabilities** |
| Secret grep | `git grep -nE "(api[_-]?key\|secret\|password\|token)\s*[:=]"` over src, stack, contracts | only secret-ARN references/identifiers; **no secret values** |
| Real-AWS dev suite | `tests/integration/test_notifications_dev.py` | **SKIP (not re-run)** — contract-only RC-1 change, no runtime/code difference; prior attempt's 13/13 dev legs (12 in full run + m-2712 single-leg retry PASS in 6.67 s) remain valid for the same runtime code |
| Board | `board threads --open --to security-reviewer --change add-notification-service --run 53867e56-…` | no threads addressed to security-reviewer this run |

## 6. Board record

- **No open threads addressed to security-reviewer** for this change/run.
- **RC-1 thread m-2810** (code-reviewer → technical-designer, major): fixed by technical-designer
  (thread status `fixed`); the fix is verified in §2 as security-neutral. It remains for the raiser
  (`code-reviewer`) to verify/close — not a security-reviewer-owned thread.
- Prior advisories RC-2…RC-8 remain with their owners as recorded in `factory/review-code.md` /
  `test-report.md`; none is a blocker or major and none is addressed to security-reviewer. No new
  security finding was raised this review, so no new board thread was opened.

## 7. Observations (non-blocking — no fix required, carried forward from prior review)

- **O-1 — `recover_pending_sends` still resolves the transport eagerly.** `notify.py:411`
  resolves `deps.get_transport()` at entry, unlike the m-2778 lazy fix in `send_emails`. All
  three callers carry the transport env after m-2757/m-2779, so there is no live failure.
  Robustness/consistency note only — not a security defect.
- **O-2 — PATCH `projectTask` empty-string `owner` not minLength-validated.** Pre-dates m-2758;
  data-quality/validation nit, no security impact (actor is the verified token subject, write is
  Cedar-gated and audited).
- **O-3 — accepted residual (harden later).** `CaptureTransport._post` uses
  `urllib.request.urlopen`, whose default opener follows redirects; a redirect from the fixed
  capture endpoint could forward the `X-Api-Key` header. The endpoint is fixed stack config chosen
  by the platform (threat model B5/E-2), out of scope of this change; optional no-redirect opener
  for a future pass.

## 8. Verdict

**PASS.** The RC-1 contract-only fix (two channel-scoped AsyncAPI message refs) introduces no
security issue and restores contract-lint compliance. No runtime or application code changed since
the prior PASS (verified by modification times and the implementation digest `68ec3f9d…`,
unchanged before and after this review). All threat-model build-time mitigations (V-1…V-7,
TM-2 post-commit ordering, TM-3 checkpoint retention, TM-4 rule-write audit, TM-5 plain-text
CR/LF-stripped email, TM-7 component-prefix check, Cedar fail-closed, SSRF-by-construction,
Secrets-Manager-only secrets, cdk-nag clean) are re-verified on the current tree by fresh checks:
security 19/19, unit 255/255, email-capture 22/22, contract 57/57, infra jest 19/19, asyncapi
validate exit 0, openspec strict valid, `cdk synth` clean, pip-audit and npm audit clean. No
blocker, no major, no new minor. The carry-forwards (V-4 gateway allowlist, TM-6 AppSync per-user
subscription auth, agent evals) remain owned by the later UI/agent changes and do not block this
change.
