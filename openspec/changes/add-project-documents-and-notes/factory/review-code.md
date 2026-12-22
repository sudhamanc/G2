# Code review (re-review): add-project-documents-and-notes

Verdict: **PASS**
Reviewer: code-reviewer · git 14d19035 (review base) · 2026-12-21
Scope: re-review after the RC-PD fixes — devops `12ddf432` (RC-PD-1 seed-once),
TD `9e091f2b` (RC-PD-2/3 design text), frontend `6303b044` (RC-PD-4/5/6), and
backend `a7eeead7` (SR-PD-1, the security review's major, reviewed here for
correctness only — the security gate is security-reviewer's). The prior review
(ed11b369 base) covered the full build; this pass verifies the six prior
findings are resolved and reviews the new diff plus what it touches.

## Summary

All six prior findings are resolved and verified in the current code. The
RC-PD-1 fix is the substantive one and it is well done: the CDK-managed
`ssm.StringParameter` is replaced by a create-only custom resource whose
handler seeds the `document-policy` parameter only when absent (`get_parameter`
→ `ParameterNotFound` → `put_parameter` **without** overwrite — no `Overwrite`
flag exists anywhere in the handler), is a deliberate no-op on Update (so CFN
drift correction can never reset an operator edit), and deletes the parameter
on stack destroy (documented lifecycle; dev cleanup leaves nothing). Both the
router's read grant and the seed function's Get/Put/Delete grants target the
exact deterministic parameter ARN — no wildcard. cdk-nag stays clean: L1 is
acknowledged for the new function and IAM4/IAM5 for the provider with the same
reasons as the delivered providers. The design-text fixes (RC-PD-2/3) correct
the impossible `content-length-range` claim and the batched-read overstatement
to the delivered mechanisms, and the frontend fixes (RC-PD-4/5/6) land exactly
as suggested with sensitive test pins. The SR-PD-1 secret-guard exemption is
parameter-scoped and marker-gated — fail-closed by construction. Two nits are
listed for follow-up; nothing blocks.

## Prior findings — verification

| Finding | Fix | Verified |
|---|---|---|
| RC-PD-1 (major, devops) — SSM drift-reset | `12ddf432` | ✅ seed-once CR; jest 56/56 (zero `AWS::SSM::Parameter` in template, no-overwrite source pin), seed-lambda pytest 8/8 |
| RC-PD-2 (minor, TD) — impossible content-length-range claim | `9e091f2b` | ✅ design states the delivered intent-size + confirm-HEAD mechanism everywhere it previously claimed the condition |
| RC-PD-3 (minor, TD) — batched-read overstatement | `9e091f2b` | ✅ D6 records the per-order read (bounded, fail-closed 503) + batch endpoint as future optimization |
| RC-PD-4 (minor, frontend) — name maxLength 255 | `6303b044` | ✅ `maxLength={500}`; 500-char input test passes |
| RC-PD-5 (minor, frontend) — 503 rendered as access-refused | `6303b044` | ✅ 403 vs 503 branched; test pins retry message and absence of "Access refused" |
| RC-PD-6 (nit, frontend) — prepend on oldest-first list | `6303b044` | ✅ append `[...list, document]`; live-bridge test updated, green |

Board: m-2374..2379 answered, verified and closed (raiser-closes); m-2570
(devops review-request) answered in-thread.

## New-diff review

### RC-PD-1 fix (`12ddf432`) — careful pass

- **Handler (`infra/lambda/project-management-document-policy-seed/.../handler.py`):**
  Create path is `get_parameter` → on `ParameterNotFound` → `put_parameter`
  without `Overwrite` — the seed-once guarantee is structural (the flag does
  not exist in the file). An existing parameter (prior deploy or operator
  edit) is never touched. Update is a no-op with no SSM call. Delete removes
  the parameter, treating `ParameterNotFound` as success. ResourceProperties
  are preferred over env defaults (delivered hub-registration pattern).
  PhysicalResourceId is static and single-resource — fine.
- **Grants:** `arn:aws:ssm:${region}:${account}:parameter${DOCUMENT_POLICY_PARAMETER}`
  is the correct deterministic SSM ARN form (parameter ARNs carry no random
  suffix); the router grant switched from the construct Ref to the same exact
  string — equivalent scope, no wildcard. Seed role: exactly the three
  parameter verbs on that ARN.
- **Nag:** `DocumentPolicySeedFunction` added to the L1 acknowledgement list;
  `DocumentPolicySeedProvider` added to the L1/IAM4/IAM5 framework
  acknowledgements with the delivered reasons. Jest suite asserts zero
  `AWS::SSM::Parameter` resources in the synthesized template.
- **Residuals (accepted, documented):** destroy deletes the parameter (stack
  lifecycle — dev cleanup intent, stated in the handler docstring and m-2570);
  a destroy+redeploy re-seeds defaults (correct — the parameter is gone).
  The TOCTOU between `get` and `put` is inert (CFN invokes a resource's
  onEvent serially; a race would fail the put-without-overwrite closed).

### SR-PD-1 fix (`a7eeead7`) — correctness pass

The exemption is marker-gated (`X-Amz-Signature=` present) and the scrub only
removes the three SigV4 parameter assignments (`X-Amz-Credential|Security-Token|Signature`),
so every other pattern keeps firing on the rest of the string and on every
other field; a secret smuggled into the same URL outside those parameters
(e.g. `&password=…`) still raises. Regression tests cover the realistic
presigned URL through the real IdempotencyGateway (moto) plus the
still-raises cases (AKIA outside a presigned URL, `password=value`, smuggled
secret, marker absent). py-common suite 429/429 green. One nit below.

### Frontend / design fixes

`6303b044` and `9e091f2b` are minimal, match the suggested fixes exactly, and
carry sensitive pins (500-char input, 503 retry message without "Access
refused", append-order cache patch). Portal documents suites 20/20 green.

## Findings (new)

### NIT-1 — nit — secret-guard scrub regex is case-insensitive while the marker gate is case-sensitive

- **File:** `packages/py-common/src/galaxy_common/secrets.py` (`_SIGV4_PARAM_RE`)
- **Owner:** backend-developer (security-reviewer owns the SR-PD-1 gate)
- **Problem:** `_is_sigv4_presigned` checks the exact-case marker, but
  `_SIGV4_PARAM_RE` carries `re.IGNORECASE`, so within a marker-gated string a
  variant-cased `X-AMZ-CREDENTIAL=<secret>` would also be scrubbed — and
  `credential` is not in `_SECRET_KV_RE`'s key list, so that shape would not be
  caught. Theoretical only (defense-in-depth guard; the stored presigned URL is
  the accepted T-I6 residual).
- **Suggested fix:** drop `IGNORECASE` from `_SIGV4_PARAM_RE` so the scrub
  casing matches the gate. Board: m-2579.

### NIT-2 — nit — seed-CR `contentHash` comment overstates behavior

- **File:** `infra/lib/project-management-stack.ts` (`DocumentPolicySeed` properties)
- **Owner:** devops-engineer
- **Problem:** the comment says the content-hash trigger exists "so a
  bundled-handler change re-invokes the idempotent seed", but a property change
  fires a CFN **Update** and the handler's Update branch is a deliberate no-op —
  nothing is re-seeded. Behavior is correct (seed-once); only the comment
  misleads a future reader.
- **Suggested fix:** reword to "triggers an Update no-op; kept for parity with
  the other CR triggers". Board: m-2580.

## What was done well

- **Seed-once is structural, not conventional:** the no-overwrite guarantee is
  enforced by the absence of the `Overwrite` flag plus the get-then-put
  existence check, and the jest suite pins both the absence of any
  `AWS::SSM::Parameter` in the template and the source-level guard — a
  regression that reintroduces a template-managed value fails the suite.
- **Exact-ARN discipline held through the refactor:** the switch from the
  construct Ref to the literal ARN kept the no-wildcard property and the
  reasoning (deterministic SSM ARNs) is documented at both grant sites.
- **SR-PD-1 fix is fail-closed by construction:** parameter-scoped scrub, not a
  blanket URL exemption; the regression tests prove genuine secrets still raise
  through the real gateway.
- **Fix commits are honest:** each names the finding, the mechanism and the
  tests; m-2570 flags its own risky spots (delete-with-stack, no live parameter
  yet, ARN determinism) instead of hiding them.

## Verdict rationale

All prior findings resolved and verified in-thread; the new diff introduces no
blockers or majors — only two nits listed for follow-up. **PASS.**

```handoff
status: PASS
change: add-project-documents-and-notes
stage: review-code
agent: code-reviewer
summary: Re-review PASS. All six prior findings (RC-PD-1..6) verified resolved: the RC-PD-1 fix (12ddf432) replaces the drift-reset SSM parameter with a create-only seed custom resource (put without overwrite, Update no-op, exact-ARN grants, nag clean; jest 56/56 + pytest 8/8), the design-text and frontend fixes land as suggested with sensitive pins, and the SR-PD-1 secret-guard exemption is parameter-scoped and fail-closed (py-common 429/429). Two nits posted for follow-up (m-2579 scrub-casing, m-2580 comment). m-2374..2379 verified+closed; m-2570 answered.
artifacts:
  - openspec/changes/add-project-documents-and-notes/factory/review-code.md
issues: []
next: factory
```