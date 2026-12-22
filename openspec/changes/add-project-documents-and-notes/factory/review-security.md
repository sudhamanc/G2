# Security Review — add-project-documents-and-notes

- **Mode:** review-security (code) — **re-review after the SR-PD-1 fix**
- **Reviewer:** security-reviewer
- **Date:** 2026-12-21 (re-review; first review 2026-12-20)
- **Inputs:** prior `review-security.md` (SR-PD-1 major / SR-PD-2 minor),
  `factory/threat-model.md`, fix commits **a7eeead7** (backend SR-PD-1,
  py-common secrets guard) and **12ddf432** (devops RC-PD-1, SSM seed-once
  custom resource), `design.md`, board m-2399 (fix handoff).
- **Baseline:** AGENTS.md §7 / §8.6; the threat model's code-review
  carry-forwards (§5 of the first review, all verified there and unchanged
  by these two commits).

## 1. Verdict

**PASS.** The prior **major** finding SR-PD-1 is resolved in the current
code (a7eeead7) and empirically re-verified; the prior **minor** SR-PD-2 was
fixed by the technical-designer (9e091f2b, board m-2395 factory decision —
thread closed). The RC-PD-1 infra fix (12ddf432) introduces **no new
security defects**: least-privilege exact-ARN grants, create-only seed, no
secrets in logs or step results. All threat-model mitigations remain
delivered (the first review's §3 table stands — neither commit touches
documents.py/notes.py, and the secrets.py change is additive and
fail-closed). No new blockers or majors.

| # | Severity | Owner | Board | Status |
|---|---|---|---|---|
| SR-PD-1 | major | backend-developer | m-2384 | **RESOLVED** at a7eeead7 — verified in-thread (m-2581), closed as raiser |
| SR-PD-2 | minor | technical-designer | m-2385 | **RESOLVED** at 9e091f2b — closed by factory (m-2395) |

## 2. SR-PD-1 re-verification (a7eeead7)

**Fix shape (matches the posted fix guidance, narrower than asked).**
`packages/py-common/src/galaxy_common/secrets.py`: a string carrying the
SigV4 presigned marker `X-Amz-Signature=` is checked with its
`X-Amz-Credential` / `X-Amz-Security-Token` / `X-Amz-Signature` parameter
assignments **scrubbed** before the patterns run
(`_scrub_sigv4_params`, regex `X-Amz-(?:Credential|Security-Token|Signature)=[^\s&"']*`).
Parameter-scoped, marker-gated — strictly narrower than skipping the two
patterns wholesale; every other pattern keeps firing on the rest of the
string and on every other field. `documents.py` untouched: idempotency stays
on intent, the URL stays stored (accepted T-I6 residual).

**Empirical re-run against the delivered patterns (this review):**

| Check | Result |
|---|---|
| Realistic production SigV4 presigned PUT URL (ASIA credential + Security-Token + Signature) passes the guard — bare string and inside the realistic intent-response shape | **PASS** |
| AKIA id in a sibling field still raises | **PASS** |
| `password=…` shape in a sibling field still raises | **PASS** |
| `Bearer …` in a sibling field still raises | **PASS** |
| Secret smuggled into the same URL (`&password=…` after the signature param) still raises — the scrub regex stops at `&`/whitespace/quote | **PASS** |
| Marker gate: URL with the marker removed gets no exemption | **PASS** |
| Bare AKIA outside any presigned URL still raises | **PASS** |

**Suites:** `packages/py-common` test_secrets.py + test_idempotency.py —
**42 passed**, including the gateway-level leg driving the real
`IdempotencyGateway` with moto persistence: the intent response persists and
the duplicate replays the original offer including the `uploadUrl`
(the duplicate-returns-original property of §8.2 holds).

**Residual observation (not a finding):** the scrub exempts the *values* of
the three SigV4 parameter names, so a genuine secret placed *as the value of
`X-Amz-Credential`* inside a marker-bearing string would be exempted. This
is inherent to the exemption's design (those values are the ephemeral bearer
credential whose storage T-I6 accepts) and is not reachable from an
attacker-controlled path — the intent response body is server-generated
(`generate_presigned_url` + fixed fields); user-controlled input lives in
other fields, which are checked unchanged. No action.

## 3. RC-PD-1 infra fix review (12ddf432)

The CDK-managed `ssm.StringParameter` (drift-corrected on every deploy,
silently reverting operator edits) is replaced by a seed-once custom
resource. Security review of the new surface:

- **Handler** (`infra/lambda/project-management-document-policy-seed/…/handler.py`):
  Create = `get_parameter` → on `ParameterNotFound` `put_parameter`
  **without** `overwrite` (no `Overwrite` flag anywhere in the handler —
  the seed-once guarantee); an existing value is never touched. Update =
  no-op. Delete = `delete_parameter` (stack destroy cleans up;
  `ParameterNotFound` is success). Logs carry the **parameter name only** —
  the policy is non-secret configuration (design › Configuration), so no
  secrets in logs or CR `Data`.
- **IAM least privilege:** seed role = `ssm:GetParameter`/`PutParameter`/
  `DeleteParameter` on the **exact** deterministic parameter ARN
  (`arn:aws:ssm:…:parameter/galaxy/dev/project-management/document-policy`,
  no wildcard — SSM parameter ARNs carry no random suffix); router role's
  read-only `ssm:GetParameter` grant moved to the same exact ARN string.
  No other SSM surface.
- **cdk-nag:** `npx cdk synth Galaxy-dev-ProjectManagement` clean — no
  violations; the new seed function joins the `AwsSolutions-L1`
  acknowledgement loop and the CR provider the framework acknowledgements.
- **Tests:** infra jest `project-management-stack.test.ts` **56 passed**
  (seed-once behavior asserted); the lambda package's own pytest suite
  **8 passed**.
- **Dependencies:** `pip-audit` over the new `uv.lock` export: **no known
  vulnerabilities** (sole direct dep boto3). `npm audit --omit=dev`:
  **0 vulnerabilities**.
- **Secrets grep** over the changed files (secrets.py, seed handler,
  stack): clean — only structural Secrets Manager **ARN** references.

## 4. Threat-model mitigations

The first review's §3 verification table stands unchanged: neither commit
touches the document/note handlers, the Cedar scoping, the presign flow,
the outbox/event path or the portal. The secrets.py change is additive and
fail-closed (verified above); the infra change preserves the exact-ARN
policy scope and the fail-closed `UploadPolicyReader` path (a missing
parameter still reads as `PolicyUnavailable` → 503 before any presign).

## 5. Board obligations

- Threads addressed to security-reviewer before starting: m-2399 (fix
  handoff — answered m-2581), m-2344 (answered 3af135d2, prior session),
  m-2109 (answered m-2129, factory decision m-2111 on record), m-1793 /
  m-1866 / m-1883 (acked, other changes).
- m-2384 (SR-PD-1): fix verified in-thread (m-2581), **verified + closed**
  as raiser. m-2385 (SR-PD-2): closed by factory (m-2395).
- No open finding threads remain on this change.
