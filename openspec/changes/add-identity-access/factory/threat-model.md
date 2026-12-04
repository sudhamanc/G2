# Threat model: add-identity-access

Mode: `threat-model` (post-LLD). Inputs: `proposal.md`, `design.md` (HLD + LLD),
`specs/identity-access/spec.md`, `contracts/openapi/identity-access.yaml`,
AGENTS.md §7/§8.6 (binding).

## 1. Assets and data classification

| Asset | Classification | Where it lives | Notes |
|---|---|---|---|
| User credentials (passwords) | Secret | Cognito user pool (directory-owned) | Galaxy never stores or re-implements them |
| Seeded user passwords (admin, PM) | Secret | Secrets Manager only (generated; never CFN state/logs) | Read by demo script at run time; Lambdas have no read grant |
| M2M client secret | Secret | Secrets Manager only (written by provisioning custom resource; only client id returned to CFN) | No rotation configured (see TM-06) |
| Access/refresh tokens | Bearer credentials | Client-side; short-lived (60 min / 30 d) | Stateless; no revocation until expiry |
| PM-to-customer assignments | Access-control data (integrity-critical) | DSQL `identity_customer_assignment` | Single source of truth for Cedar context; tampering = privilege change |
| Roles / role assignments | Access-control data (integrity-critical) | DSQL `identity_role`/`identity_user_role` + Cognito groups | 1:1 role↔group mapping |
| Audit entries | Security evidence | DSQL `identity_audit_entry` (append-only by convention) | Admin-readable only |
| User emails, group membership | PII-adjacent, minimal | Cognito; mirrored in `identity_user` | Admin-only read surface |
| Demo customers/records | Synthetic sample data | DSQL `identity_demo_customer*` | No real customer data in this change |
| Cedar schema + policies | Security configuration | Verified Permissions policy store (CDK-managed) | Default-deny |
| Idempotency records | Operational | DynamoDB `galaxy-idempotency`, principal-scoped, TTL | TM-01 binding keeps principals from replaying each other's results |

No secrets or PII in step results, events or logs by design (no durable executions, no events in this change); py-common redaction applies (flagged as non-exhaustive — accepted).

## 2. Trust boundaries and entry points

| Boundary / entry point | Exposure | Controls |
|---|---|---|
| Public internet → identity HTTP API (`/tmf-api/identityAccessManagement/v1`) | Public | **Handler-side** JWT auth (`galaxy_common.auth` in `tmf_handler`), stage throttle 100 rps / 50 burst; TMF-shaped 401 |
| Cognito hosted UI (PKCE sign-in) + token endpoint | Public | PKCE, `preventUserExistenceErrors`, registered clients only; MFA off (recorded) |
| Cognito client-credentials token endpoint | Public | Client secret required; secret only in Secrets Manager |
| Baseline health endpoint | Public, unauthenticated | Recorded decision: GET-only, no data, no side effects, throttled, opaque version hash |
| Handler → Verified Permissions `IsAuthorized` | AWS-internal | Fail closed: timeout/error → 503 + audit, never allow |
| Handler → DSQL / DynamoDB / Secrets Manager / Cognito admin APIs | AWS-internal | Least-privilege per-function IAM roles, scoped to pool/tables/secret paths; `cdk-nag` |
| Custom resources (seed, M2M provisioning) | CFN-invoked | Idempotent get-or-create; secret values never returned to CFN |
| Demo/smoke scripts | Operator-run | Read secrets from Secrets Manager at run time; tokens via env vars (never logged) |
| Later component APIs (future) | — | Same authorizer seam / `tmf_handler(auth=…)` convention; this change sets the platform pattern |

Not applicable to this change: outbound registry URLs (no SSRF surface — `jwks_url` is derived from the fixed issuer config, never from request input), callback/webhook endpoints (none), agents/MCP tools and prompt injection (none), DLQ redrive (no events).

## 3. STRIDE table

| # | Threat | Element | S/T/R/I/D/E | Likelihood / Impact | Required mitigation | Design covers? |
|---|---|---|---|---|---|---|
| T-1 | Forged/tampered token accepted | `galaxy_common.auth` | S | Low / High | RS256 signature vs JWKS, `iss`, `exp`/`nbf`/`iat`, audience via `aud`-or-`client_id`, explicit `algorithms=["RS256"]` (no `none`/HS* confusion) | Partial — signature/iss/exp/aud specified; **algorithm pinning and `token_use` not stated** (TM-01) |
| T-2 | ID token or wrong-token-type accepted as access token | `galaxy_common.auth` | S | Low / Medium | Verify `token_use == "access"` | **No** (TM-01) |
| T-3 | User misclassified as machine `Client` principal → gains M2M demo permit (all records) | `galaxy_common.auth` → `galaxy_common.policy` | E | Low / Medium (demo data; but helper is the platform-wide convention) | Deterministic kind rule: `sub == client_id` ⇒ Client, else User; never "absence of `cognito:groups`" | **Not specified** (TM-01) |
| T-4 | Handler forgets `auth=AuthConfig` → anonymous endpoint | `tmf_handler` wiring | E | Medium / High (§8.6 violation) | Auth required by default; explicit opt-out only for standalone handlers (health) | **No — opt-in convention** (TM-02) |
| T-5 | Stolen token replayed | All protected APIs | S | Low / Medium | 60-min expiry bounds replay; no revocation infra (recorded); idempotency keys principal-scoped (TM-01 binding) so callers cannot replay each other's idempotent results | Yes (expiry + TM-01 binding; revocation deferred, recorded) |
| T-6 | Algorithm confusion (HS256 with public key as secret) | JWT verification | S | Low / High | PyJWT `algorithms=["RS256"]` pinned; JWKS keys are RS256-only | Not stated (TM-01) |
| T-7 | JWKS-fetch amplification (random `kid` tokens force refetches) | `galaxy_common.auth` | D | Low / Low | Cached `PyJWKClient` per URL; stage throttle bounds rate | Partial (throttle noted; refetch guard not) (TM-08) |
| T-8 | Policy-service outage converts to allow | `galaxy_common.policy` | R | Low / High | Fail closed: single VP call, ~3 s timeout, no retry; timeout/error → 503 + `failed` audit; Cedar default-deny | Yes (Decision 3/4, helper step 7) |
| T-9 | Denial audit-write failure turns denial into allow | helper audit path | R | Low / High | Audit write failure must propagate as contained 500 (still denied), never swallowed | Implied ("write … then raise") — **make explicit** (TM-05) |
| T-10 | PM reads unassigned customer's data (IDOR) | demo collection handlers | I | Low / High | Per-item Cedar decision with `targetCustomer` context; collection queries row-filtered in handler from DSQL assignments; `customer=` filter on unassigned customer → 403 | Yes (Decision 4/5; filtering key is typed `customer_key` column) |
| T-11 | PM self-assigns customers or roles (privilege escalation) | admin APIs | E | Low / High | All admin surfaces gated by `manageIdentity`/admin policy — only `admin` role is permitted; non-admin → 403 + audit; assignment targets validated against `demo_customer` | Yes (Cedar default-deny; spec scenarios 20/27/30) |
| T-12 | Role granted to attacker via admin API abuse | `userRole` | E | Low / Medium | Admin-only; audit entry per change; system-role names immutable; unique role name | Yes (with TM-03 revocation-window caveat) |
| T-13 | Role revocation/demotion not effective until token expiry | `cognito:groups` claim | E | Medium / Medium | Bounded by 60-min access-token lifetime; record alongside the deactivation window; future `origin_jti` revocation | Partial — deactivation window recorded; **role-removal window not recorded** (TM-03) |
| T-14 | Mass assignment via TMF PATCH (`isSystem`, `id`, `createdAt` patchable) | `role` PATCH | T | Low / Medium | Explicit allowlist of mutable fields (`name` for non-system, `description`); Pydantic ignores extras but merge-patch handler must not apply unknown keys | Contract restricts `RoleUpdate` to `name`/`description`; handler allowlist not stated (TM-04) |
| T-15 | Audit tampering (modify/delete entries) | `identity_audit_entry` | T/R | Low / Medium | Append-only by convention; admin-only read via Cedar; same DSQL role can write — record limitation; optional DB-user restriction later | Partial (convention only) (TM-05) |
| T-16 | Audit read by non-admin | `auditEntry` | I | Low / High | Cedar admin-only policy; 403 + no entries | Yes |
| T-17 | Secret leakage (M2M secret, seeded passwords) via CFN state, logs, responses, DSQL | custom resources, handlers | I/D | Low / High | Secrets → Secrets Manager only; custom resource returns only client id; py-common redaction + `assert_no_secrets`; inspection test (scenario 7) | Yes; **custom-resource log redaction of `ClientSecret` from `DescribeUserPoolClient` needs build verification** (TM-06) |
| T-18 | Credential brute force against public token endpoint (MFA off) | Cognito pool | S | Low / Low (2 seeded users, strong generated passwords) | Record acceptance or enable Advanced Security Mode (compromised-credentials detection) | Not addressed (TM-07) |
| T-19 | DoS via unauthenticated traffic reaching Lambdas (handler-side auth) | HTTP API | D | Low / Low | Stage throttle (100 rps / 50 burst); showcase volumes | Yes (recorded trade-off) |
| T-20 | `GALAXY_POLICY_FORCE_FAIL` toggle abused | env var | D | Low / Low | Availability-only effect (forces denial, never allow); never set by the stack; not settable via any API | Yes |
| T-21 | Orphaned secrets/client after teardown | Secrets Manager, Cognito client | I | Low / Low | Teardown runbook: delete galaxy secret paths and the non-CFN M2M client; user-pool caveat already noted | Partial (user pool noted; secrets/M2M client not) (TM-06) |
| T-22 | Cross-caller idempotency replay | `galaxy_common.idempotency` | S/R | Low / Medium | Principal-scoped effective keys from verified claims (TM-01 binding); build-stage check that two callers with same key get different effective keys | Yes (design §TM-01 binding) |

## 4. Galaxy-specific checks

- **SSRF via registry URLs:** N/A — no integration hub, no outbound registry calls. The only outbound URL the auth path uses is the JWKS endpoint, derived from the fixed `GALAXY_AUTH_ISSUER` config, never from request input. Pass.
- **Callback spoofing:** N/A — no callback endpoints (no async flows). Pass.
- **IDOR (PM sees only assigned customers):** the core control of this change. Enforced at two layers: per-item Cedar decision with `targetCustomer` from DSQL assignments, and handler-side row filtering on the typed `customer_key` column for collections. Assignment reads happen at decision time (no staleness/fail-open sync window — the entity-sync alternative was correctly rejected). Pass, with the build-stage requirement that row filtering is applied **before** serialization and that the helper is the only decision path (convention + review, recorded).
- **Prompt injection / agent tool overreach:** N/A — no agents or MCP tools in this change. Pass.
- **Secrets in step results, logs or events:** no durable steps and no events; secrets confined to Secrets Manager; redaction inherited (non-exhaustive — accepted). Custom-resource log redaction is a build verification item (TM-06).
- **Mass assignment in TMF PATCH:** contract `RoleUpdate` allows only `name`/`description`; handler must apply an explicit mutable-field allowlist (TM-04).
- **DLQ replay safety:** N/A — no events, no DLQ in this change. Idempotency for commands is principal-scoped and covered (T-22).

## 5. Findings

| Id | Severity | Area | Owner | Detail and fix guidance |
|---|---|---|---|---|
| TM-01 | **major** | `galaxy_common.auth` token validation | technical-designer | The LLD specifies signature/`iss`/`exp`/`nbf`/`iat`/audience checks but leaves three validation details open, each with a fail-open or token-substitution path: (1) **principal-kind classification** — the rule deciding `Caller.kind` is not stated; if it keys on absence of `cognito:groups`, a user with no group memberships could be classified as `Client` and receive the `m2mReadDemoCollection` permit (all demo records). Fix: deterministic rule — `sub == client_id` ⇒ `Client`, otherwise `User` (Cognito guarantees `sub == client_id` only for client-credentials tokens). (2) **`token_use`** — require `token_use == "access"`; otherwise an ID token (same pool, same signature, carries `cognito:groups`) is accepted as a bearer token. (3) **algorithm pinning** — require `algorithms=["RS256"]` explicitly in `jwt.decode`/`PyJWKClient` usage so `none`/HS256 confusion is impossible. Add all three to the `authenticate()` spec (steps 2–4) as build-verification requirements. |
| TM-02 | **major** | auth enforcement wiring | technical-designer | Handler-side auth is **opt-in per handler** (`tmf_handler(..., auth=AuthConfig(...))`); a handler that omits it silently becomes an anonymous endpoint, violating §8.6 "every API is authenticated" — and this pattern is being set as the platform convention every later component copies. Fix: invert the default — `tmf_handler` requires an explicit auth decision (auth config present, or an explicit `exempt=True` marker reserved for standalone handlers like health, reviewed at build time); missing the decision fails at handler construction, not at runtime. |
| TM-03 | minor | role revocation window | technical-designer | The ≤60-min deactivation window is recorded, but the equivalent window for **role removal/demotion** is not: a removed admin keeps `cognito:groups: ["admin"]` on their existing token for up to 60 min, so `adminFullAccess` still permits. Record it alongside the deactivation risk (same bound, same future `origin_jti` revocation option); spec scenario 19 already uses a fresh token, so no spec change. |
| TM-04 | minor | TMF PATCH mass assignment | technical-designer | `RoleUpdate` (merge-patch) must be applied through an explicit mutable-field allowlist (`name` for non-system roles, `description`); `id`, `isSystem`, `createdAt`, `href` must never be patchable even if present in the body. Add to the LLD handler spec as a build-verification item. |
| TM-05 | minor | audit integrity | technical-designer | Two clarifications: (1) make explicit that a failure of the deny/503 **audit write** propagates as a contained 500 — the request stays denied (fail closed) and the entry is lost only in that case; (2) record that `identity_audit_entry` is append-only by convention only — the shared DSQL role can write/delete it; acceptable for the showcase, note the limitation (optionally restrict via a dedicated insert-only DSQL database user later). |
| TM-06 | minor | secret lifecycle and teardown | technical-designer | (1) Add build verification that the M2M provisioning and seed custom resources never log the `ClientSecret`/generated passwords returned by Cognito APIs (redaction + `assert_no_secrets` on their log path). (2) No rotation for the M2M secret or seeded passwords — record acceptance for the showcase (Secrets Manager rotation is a later hardening item). (3) Teardown runbook: `cdk destroy` leaves the non-CFN M2M client **and its Secrets Manager secret** (valid credentials, ~$0.40/month); add explicit cleanup steps next to the existing user-pool caveat. |
| TM-07 | minor | credential brute force | technical-designer | MFA is off (recorded, showcase) and Cognito Advanced Security Mode (compromised-credentials / account-takeover detection) is not addressed; the token endpoint is public. With 2 seeded users on strong generated passwords the exposure is low — record the acceptance explicitly, or enable Advanced Security Mode if within the free tier. |
| TM-08 | minor | JWKS refetch amplification | technical-designer | Unknown-`kid` tokens trigger a JWKS refetch; bound it (e.g. refetch at most once per N seconds per URL, or cap refetches) so random-`kid` traffic cannot amplify outbound calls. Stage throttle already bounds the rate; low priority. |

### Accepted risks (recorded, no action)

- Health endpoint unauthenticated (bounded liveness probe, opaque version) — recorded decision carried from change 1.
- M2M `Client` principal sees all demo records (demo-scope grant) — real component policies scope M2M properly with their components.
- Deactivation window ≤ 60 min; no token revocation infrastructure.
- `GALAXY_POLICY_FORCE_FAIL` test toggle — availability-only, never set by the stack.
- Pattern-based redaction inherited from py-common is not exhaustive.
- Cedar inline principal-entity attributes may need the context-roles fallback — syntax verification at build time; semantics fixed by spec.

## 6. Verdict

**CHANGES_REQUESTED (cycle 1, superseded by §7).** Two major design gaps: the unspecified token-validation details in `galaxy_common.auth` (TM-01) and the opt-in auth wiring (TM-02). See §7 for the re-verification outcome.

## 7. Re-verification (cycle 2) — all findings verified closed

Re-checked TM-01…TM-08 against the revised `design.md` body text:

| Id | Status | Where closed (design.md) |
|---|---|---|
| TM-01 | **Closed** | `galaxy_common.auth` steps 2/4/6: explicit `algorithms=["RS256"]` pinning (never a default admitting `none`/HS256); `token_use == "access"` required (missing/other → 401 `InvalidTokenType`); deterministic kind rule — `kind = "client"` **iff** `sub == client_id`, explicitly "never key the kind on the absence of `cognito:groups`", with the fail-open rationale recorded. Build-verification requirements list unit tests for all three (group-less user stays `User`; ID token rejected; HS256/`none` rejected). |
| TM-02 | **Closed** | `tmf_handler` is now **required-by-default**: raises **at handler construction** if neither `auth=AuthConfig(...)` nor `exempt=True` is supplied; `exempt=True` reserved for deliberately public handlers, code-reviewed against §8.6; health probe unaffected (standalone, never uses `tmf_handler`); existing sample handler gets an explicit `exempt=True` in this change. |
| TM-03 | **Closed** | Security-flag (c) now records the revocation window covering **both** deactivation **and** role removal/demotion (removed admin keeps `cognito:groups: ["admin"]` ≤ 60 min), same bound and same future `origin_jti` option. |
| TM-04 | **Closed** | Explicit TMF merge-patch allowlist: `name` (non-system roles only) and `description`; `id`/`href`/`@type`/`isSystem`/`createdAt`/`updatedAt` never applied; build-verification unit test for a PATCH carrying `isSystem: true` or `id`. |
| TM-05 | **Closed** | Helper step 7: audit-write failure propagates as a contained TMF 500 and the request **stays denied** — never swallowed into a silent allow; audit design records the append-only-by-convention limitation (shared DSQL role can write; insert-only DB user is a later hardening item; no API updates/deletes audit entries). |
| TM-06 | **Closed** | Custom-resource log redaction is a build-verification test (M2M secret and seeded passwords never logged); no-rotation recorded as explicit acceptance; teardown runbook adds explicit cleanup of the galaxy secret paths and the orphaned `galaxy-dev-m2m` client. |
| TM-07 | **Closed** | MFA-off / no Advanced Security Mode acceptance recorded in the user-pool spec and security-flag (h), with compromised-credentials detection noted as later hardening. |
| TM-08 | **Closed** | JWKS refetch on unknown `kid` rate-limited to at most one per `jwks_url` per 60 s, on top of the stage throttle. |

No new issues introduced by the revision; the accepted-risk list in §5 stands unchanged.

## 8. Final verdict

**PASS.** All eight findings (2 major, 6 minor) are closed in the revised design. The handler-side JWT authentication substitution is now specified with the validation details a gateway authorizer would have provided (signature + algorithm pinning, `iss`, `exp`/`nbf`/`iat`, `token_use`, `aud`-or-`client_id` audience, deterministic principal-kind rule), auth enforcement is required-by-default with construction-time failure, and the remaining items are recorded acceptances or build-verification test requirements. Proceed to planning (`delivery-planner`).

```handoff
status: CHANGES_REQUESTED
change: add-identity-access
stage: threat-model
agent: security-reviewer
summary: STRIDE threat model of the identity-access design written. Fail-closed VP decisions, principal-scoped idempotency, Secrets-Manager-only secrets and per-item IDOR enforcement are sound. Two major gaps: galaxy_common.auth leaves principal-kind classification, token_use and algorithm pinning unspecified (potential User→Client misclassification fail-open), and handler-side auth is opt-in per handler rather than required-by-default (a forgotten auth= silently creates an anonymous endpoint — the pattern later components will copy). Six minors recorded (role-revocation window, PATCH allowlist, audit-write failure path, secret rotation/teardown orphans, brute-force acceptance, JWKS refetch bound).
artifacts:
  - openspec/changes/add-identity-access/factory/threat-model.md
issues:
  - id: threat-model-1
    severity: major
    owner: technical-designer
    detail: design.md "galaxy_common.auth — authentication helper": specify (1) deterministic principal-kind rule (sub == client_id ⇒ Client, else User — never absence of cognito:groups), (2) token_use == "access" verification, (3) explicit algorithms=["RS256"] pinning in JWT decode; add as build-verification requirements.
  - id: threat-model-2
    severity: major
    owner: technical-designer
    detail: design.md "Authentication and authorization architecture": make auth required-by-default in tmf_handler (explicit exempt marker for standalone handlers like health) so a handler that omits auth fails at construction instead of silently exposing an anonymous endpoint.
  - id: threat-model-3
    severity: minor
    owner: technical-designer
    detail: Record the role-removal/demotion revocation window (≤60 min, cognito:groups on existing tokens) alongside the deactivation-window risk.
  - id: threat-model-4
    severity: minor
    owner: technical-designer
    detail: Specify an explicit mutable-field allowlist for TMF merge-patch (role PATCH: name for non-system, description only; id/isSystem/createdAt/href never patchable).
  - id: threat-model-5
    severity: minor
    owner: technical-designer
    detail: Make explicit that deny/503 audit-write failure propagates as contained 500 (request stays denied); record audit table is append-only by convention only (shared DSQL role can write).
  - id: threat-model-6
    severity: minor
    owner: technical-designer
    detail: Add build verification that custom resources never log Cognito-returned secrets; record no-rotation acceptance; extend teardown runbook to delete the orphaned M2M client and its Secrets Manager secret.
  - id: threat-model-7
    severity: minor
    owner: technical-designer
    detail: Record acceptance of MFA-off / no Advanced Security Mode against public token-endpoint brute force, or enable compromised-credentials detection.
  - id: threat-model-8
    severity: minor
    owner: technical-designer
    detail: Bound JWKS refetches on unknown kid (rate-limit refetch per jwks_url) to prevent refetch amplification.
questions:
next: factory
```
> The handoff block above is the cycle-1 output, superseded by the re-verification in §7–§8. Final handoff:

```handoff
status: PASS
change: add-identity-access
stage: threat-model
agent: security-reviewer
summary: Re-verification of TM-01..08 against the revised design.md: all eight findings closed — deterministic principal-kind rule (sub == client_id), token_use == "access" check, RS256 algorithm pinning, required-by-default auth with construction-time failure and reviewed exempt marker, revocation window recorded for deactivation and role removal, TMF PATCH mutable-field allowlist, audit-write failure stays denied, custom-resource secret-log verification plus no-rotation acceptance and teardown runbook, brute-force acceptance recorded, JWKS refetch rate-limited. No new issues introduced. Threat model PASS; proceed to planning.
artifacts:
  - openspec/changes/add-identity-access/factory/threat-model.md
issues:
next: factory
```
