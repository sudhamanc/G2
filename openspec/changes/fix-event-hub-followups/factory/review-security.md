# Security review: fix-event-hub-followups

Mode: `code` (post-test). Inputs: `factory/threat-model.md` (T-1…T-16, TM-F1…TM-F5),
`design.md` (HLD + LLD), `factory/test-report.md`, build commits
(e0f2e75, b4a9998, da24e66, a5a302f, 393905f, 88c6412, 7cc7026, ae83684) and test
commits (abc4baf, 7e0d6ed), AGENTS.md §8.6. Board review-requests answered in-thread:
m-0318 (devops 5.1), m-0321 (backend build), m-0322 (test hardening).

## Verdict

**PASS.** No blocker or major finding. Every threat-model mitigation for the
new/changed surfaces is present in the built code and verified against the
synthesized CDK template. Two minors are listed (stale docstring, inaccurate CDK
comment — both cosmetic, posted to the board for their owners); the two
design-wording minors from the threat model (TM-F1 wording, TM-F2 record) remain
open board threads owned by `technical-designer` (m-0313, m-0314) — the TM-F1
*build* half (demo-consumer canary skip) IS implemented and verified here.

## Threat-model mitigations verified (against the built code)

| # | Mitigation | Verified? | Evidence |
|---|---|---|---|
| T-2 | `DeleteRule` name derived from the registration row; never scan-and-delete; `disable_rule` removed | **Yes** | `subscriptions.py:401` (unregister: `row[8] or rule_name_for(row[2])`), `subscriptions.py:309-313` (`_compensate` deletes only `record["rule_name"]`); `provisioning.py:499-519` (`delete_delivery_rule`, `ResourceNotFoundException` = success); `deps.py` protocol has no `disable_rule`; repo-wide grep finds no caller (only comments). |
| T-3 | Reconciliation: prefix + `owner=event-hub` tag + consumer-scoped active-row check + grammar check + per-rule containment; parameterized DSQL | **Yes** | `provisioning.py:743-827`: `ListRules(NamePrefix=galaxy-eventhub-, bus)`, tag gate (`:777`), `_CONSUMER_ID_RE` grammar skip (`:780`), parameterized consumer-scoped `SELECT … WHERE consumer_id = %s AND state = %s` (`:125-127`, `:790-796`), per-rule try/except (`:812-819`), `ResourceNotFoundException` = already gone (`:802-805`), metric + correlation-logged deletion (`:806-811`). |
| T-5 / TM-F1 | Canary = JSON structure from validated values; `detail.canary` + `galaxy.eventhub.canary.*` namespace; demo consumer skips canaries | **Yes** (build half) | `provisioning.py:522-580` (`synthesize_canary` — dict built from `parsed_query` values, `json.dumps` for `Detail`, never concatenated; mirrors `derive_rule_pattern` precedence); `demo/consumer.py:97-106` — canary skip runs BEFORE the dedupe claim and fault check, logged with correlation id, never dead-lettered. Design wording correction (m-0313) still pending with technical-designer. |
| T-9 | Single `time.monotonic()` deadline bounds verification; expiry → compensate (delete rule, delete hub-owned queues, retire row) → 503, key not consumed | **Yes** | `subscriptions.py:245-263` (one `deadline = monotonic() + activation_budget_s()`, verification block routes every exception through `_compensate`); `provisioning.py:622-663` (stage A capped 5 s inside the deadline, stage B bounded by it, `_activation_timeout()` = fixed-reason `TmfApiError`); ICA-03 re-verified in `packages/py-common/src/galaxy_common/handler.py` (TmfApiError propagates through the idempotency gateway as an exception → key not consumed). Observation (not a finding): the final stage-B long-poll (`WaitTimeSeconds=5`) can overshoot the deadline by ≤ ~5 s — still inside the 30 s Lambda timeout; accepted. |
| T-12 | No raw AWS error detail through the 503s | **Yes** | Fixed reason strings only (`DeliveryActivationTimeout`, `DeliveryPolicyNotApplied` — `provisioning.py:583-589, 711-715`); downstream `ClientError`s inside the verification block raise through compensation without code mapping; contract 503 examples carry only the two fixed reasons (`contracts/openapi/event-hub.yaml`, commit 65a282b — description-only, same `Error` schema). |
| T-13 | Least-privilege IAM deltas; probe-queue policy; `cdk-nag` clean; tagged | **Yes** | `npx cdk synth Galaxy-dev-EventHub` exit 0 (nag clean). Synthesized template checked: API role = `PutRule, TagResource, PutTargets, RemoveTargets, DescribeRule, DeleteRule, PutEvents` — **no `DisableRule`** — scoped to `rule/galaxy-eventhub-*` + `rule/galaxy-events/galaxy-eventhub-*`; sweeper = exactly `ListRules` (bus ARN) + `ListTagsForResource`/`DeleteRule` (both ARN forms, hub namespace) + the delivered `PutEvents`; probe queue = retention 300 s, visibility 5 s, tags `owner=event-hub` + §7 tags, resource policy = Allow `events.amazonaws.com` → `sqs:SendMessage` (`aws:SourceAccount` + `aws:SecureTransport`) + SSL-only deny; API role's SQS grant (`galaxy-eventhub-*` wildcard) covers the probe queue's `ReceiveMessage`/`DeleteMessage`/`GetQueueUrl`; demo-consumer role stays per-queue. Infra jest 26/26 green (incl. the 5 new policy assertions). |
| T-14 | Probe-queue name collision-proof by grammar | **Yes** | `config.py:28` (`galaxy-eventhub-_probe`); consumer grammar `^sqs:([a-z][a-z0-9-]{1,39})$` (`provisioning.py:106`) rejects the underscore — no consumer registration can produce the name; the name still matches the delivered `galaxy-eventhub-*` SQS IAM namespace (synth-verified). |
| T-16 | Delivered closures not regressed; reconciliation after the outbox sweep in its own try/except | **Yes** | `sweeper.py:256-269` (reconciliation runs after the tables loop, own try/except, `ReconcileErrors` metric, republish totals unaffected); the build diff touches no publish-boundary, redrive, dedupe or outbox-republish code path. |
| T-1/T-4/T-6/T-7/T-8/T-10/T-11/T-15 | Unchanged-surface inheritances + recorded acceptances | **Yes** | Auth code untouched (handler-side JWT + fail-closed Cedar, `subscriptions.py:145-151, 445-450`); `HubCreate` still closed (`callback` + `query` only, `subscriptions.py:133-142`); query grammar/bounds unchanged; no outbound HTTP fetch anywhere in the diff (SSRF N/A); canary content bounded by construction (UUID marker + grammar-pinned ≤256-char query values); TM-F3/4/5 acceptances stand. |

## Standard checks (AGENTS.md §8.6 / review checklist)

- **Access:** no new HTTP surface; register/unregister keep handler-side JWT + Cedar
  (fail closed); sweeper remains a plain scheduled Lambda with no HTTP surface (TM-02).
  IAM least privilege verified against the synthesized template (above); no IAM users.
- **Input handling:** query/callback grammar validated before any provisioning
  (unchanged); canary synthesized as a JSON structure from validated values;
  reconciliation DSQL lookup parameterized; the sweeper's `{table}` interpolation is
  the delivered regex-validated-identifier path (unchanged, D9/T-7); no `eval`/`exec`/
  `os.system`/`subprocess` in the changed code; no f-string-built SQL in the changed
  files; `json.loads` on probe-queue bodies is contained per message
  (`provisioning.py:648-651`).
- **Secrets:** no new secrets, SSM params or Secrets Manager entries; repo grep over
  the changed files finds no credential literals (only `next_token` pagination
  variables and doc text); the canary carries no PII/secrets by construction
  (TM-F4 acceptance); logs carry correlation ids, rule names and metrics — no
  envelope bodies or tokens.
- **Dependencies:** `uvx pip-audit` (services/event-hub): no known vulnerabilities;
  `npm audit --omit=dev` (root): 0 vulnerabilities.
- **Frontend:** N/A — no UI change in this change.
- **Agents/MCP:** N/A — no agent or MCP change (forward note from the threat model
  stands: treat the new 503 reasons and canaries as untrusted tool-output data).

## Findings

| Id | Severity | Owner | File:line | Detail and fix guidance |
|---|---|---|---|---|
| SEC-1 | minor | backend-developer | `services/event-hub/src/event_hub/provisioning.py:155-166` | `rule_name_for`'s docstring still says unregister "disables the existing rule even when the row's `rule_name` column is NULL" — stale after D2 (the rule is now **deleted**, `subscriptions.py:394-403`). Cosmetic, but it describes the wrong lifecycle action on a security-relevant function; a future agent reading it could reintroduce `DisableRule`. Fix: update the docstring to "removes/deletes". Posted as board message to @backend-developer. |
| SEC-2 | minor | devops-engineer | `infra/lib/event-hub-stack.ts` (ProbeQueue block, ~line 696) | The probe-queue comment says the `owner=event-hub` tag means "the hub owns it and may delete it on registration compensation" — compensation (`_compensate` → `delete_hub_queues`) only deletes the queues named in the registration record; the probe queue is never deleted by any code path. Cosmetic inaccuracy; the tag itself is correct and useful (ownership visibility). Fix: correct the comment. Posted as board message to @devops-engineer. |

Both findings are cosmetic documentation defects — neither changes runtime
behavior — hence PASS with minors listed.

## Board

- Review-requests answered in-thread: m-0318 (CDK deltas — T-13/T-14 verified
  against the synthesized template), m-0321 (backend build — T-2/T-3/T-5/T-9/T-12/T-16
  verified), m-0322 (test hardening — harness wiring is test-only, no security
  impact; the zero-budget deadline math cannot mask a stage-A hang: stage A's
  first `describe_rule` runs, then the deadline check fires → 503).
- Findings posted: one message per finding (SEC-1 → @backend-developer,
  SEC-2 → @devops-engineer), both minor/non-blocking.
- Open threads from the threat-model stage addressed to technical-designer
  (m-0313 TM-F1 wording, m-0314 TM-F2 record) remain open and non-blocking;
  the TM-F1 build half (demo-consumer canary skip) is verified implemented here.

```handoff
status: PASS
change: fix-event-hub-followups
stage: review-security
agent: security-reviewer
summary: Security code review PASS — every threat-model mitigation (T-1…T-16) verified against the built code and the synthesized CDK template: name-derived DeleteRule with no disable_rule caller left, three-guard orphan reconciliation with a parameterized consumer-scoped lookup, JSON-structured canary from validated values with the demo consumer skipping canaries before dedupe, single-deadline activation window compensating to a fixed-reason 503 with the idempotency key unconsumed (ICA-03 re-verified), least-privilege IAM deltas (API role gains DeleteRule/RemoveTargets and loses DisableRule; sweeper gains exactly ListRules/ListTagsForResource/DeleteRule; probe queue with SourceAccount+SecureTransport policy, SSL deny, owner tag), grammar-proof probe-queue name, and reconciliation contained after the outbox sweep. pip-audit and npm audit (prod) clean; cdk synth exit 0 (nag clean); infra jest 26/26. Two cosmetic minors (stale disable-era docstring in rule_name_for; inaccurate probe-queue deletion comment in the CDK) posted to their owners; the TM-F1/TM-F2 design-wording threads stay open with technical-designer as recorded.
artifacts:
  - openspec/changes/fix-event-hub-followups/factory/review-security.md
issues:
  - id: review-security-1
    severity: minor
    owner: backend-developer
    detail: SEC-1 — provisioning.py rule_name_for docstring still says unregister "disables" the rule (stale after D2 — it is deleted). Update the docstring; cosmetic, non-blocking.
  - id: review-security-2
    severity: minor
    owner: devops-engineer
    detail: SEC-2 — event-hub-stack.ts ProbeQueue comment claims the hub "may delete it on registration compensation"; no code path deletes the probe queue. Correct the comment; cosmetic, non-blocking.
questions:
next: factory
```
## Re-review addendum — defect fixes (DEF-6.2-1/2/3/4) · security-reviewer · PASS · 2026-12-07T22:44Z

Re-review of the three security-relevant defect-fix commits (the original review predated them). Verdict: **PASS — zero findings.**

- **4be7462 (DEF-6.2-3, IAM — primary surface):** verified against a fresh `cdk synth Galaxy-dev-EventHub` (exit 0, cdk-nag clean). `events:ListRules` is now its own statement scoped to exactly `rule/galaxy-events/*` — read-only, the resource form EventBridge actually evaluates, confined to the hub's own bus. The tag/delete statement keeps its hub-namespace scope; no `DisableRule` reintroduced. The new reclaim pair is exactly `sqs:GetQueueUrl` + `sqs:DeleteQueue` on `galaxy-eventhub-*` — no send/receive/attribute/tag writes. No confused-deputy path: deletion is only inducible by retired `event_subscription` rows written by the authenticated, Cedar-authorized API with grammar-validated consumer ids. Infra jest 26/26 pin the new statements.
- **d21cee7 (DEF-6.2-1, deferred reclaim):** candidates require retired + hub-owned + grace-expired (clamped >= 61 s) + `NOT EXISTS` an active registration; parameterized SQL; delete-before-claim with a `state='retired'` guard; pre-provisioned queues never touched. The documented residual race is availability-only, millisecond-scale, same-consumer, and converges via the fixed-reason 503 `QueueNameInCooldown` backstop — not a security finding.
- **16bc49a (DEF-6.2-4, ResourceARN):** parameter-name fix only; the tag path carries rule ARNs and ownership tags — no secret/PII exposure.
