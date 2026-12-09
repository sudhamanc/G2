# Security review: add-product-ordering

Mode: `code` (post-test). Inputs: the handoff's file list, `git diff` (branch
`change/add-product-ordering`), `factory/threat-model.md` (T-1…T-24,
TM-PO-01/02 closures), AGENTS.md §8.6, board review-requests m-0289/m-0292
(risky spots named by backend-developer and devops-engineer). Read-only — no
code edited.

## Verdict

**PASS** (minor-only findings, listed below; no blocker or major).

## Threat-model mitigations verified in code

| Mitigation | Verified | Where |
|---|---|---|
| Fail-closed Cedar (`manageProductOrder` on every command; deny→403+audit, VP error→503+audit, no retry) | Yes | `packages/py-common/src/galaxy_common/policy.py` `authorize()` (re-verified); every command route calls `orders._authorize()`: create (`accept.py:483`), PATCH (`orders.py:457`), report/hold/unhold (`reports.py:96,180`), cancel (`cancellation.py:110`), relationship POST (`relationships.py:137`). Reads are auth-only per D12/AR-2 (recorded accepted risk). |
| Principal-scoped idempotency | Yes | `packages/py-common/src/galaxy_common/idempotency.py` — effective key `{handler}#{principal}#{hash(resolved_key)}`, principal from the **verified** caller contextvar (re-verified). `Idempotency-Key` required on create, status report, cancel and relationship POST (`IdempotencySpec(required=True)`); failed commands do not consume the key (ICA-03 exception-propagation contract in `handler.py`). |
| Closed payloads (mass assignment T-5/T-6) | Yes | `extra="forbid"` on `ProductOrderCreate` (`accept.py:135`), `ProductOrderUpdate` (`orders.py:413`), `CancelProductOrderCreate` (`cancellation.py:54`), `ProductOrderItemRelationshipCreate` (`relationships.py:80`), `FulfillmentStatusReport` (`reports.py:64`). `state`/`id`/`href`/`creationDate` are not patchable; PATCH null-rejected; PATCH state-guarded to `acknowledged`/`inProgress` (`orders.py:464`). 400 names the offending key. |
| M2M secret handling | Yes | `m2m.py` reads the secret from Secrets Manager at run time (`galaxy/dev/product-ordering/m2m-client-secret`), caches only the **token** (55 min), never logs/returns the secret; the token-exchange error path names only the exception type and never echoes the request (`m2m.py:93-95`). Sentinel-leak tests pass (`tests/security/test_product_ordering_security.py::test_c_*`). `git grep` for secret patterns across `services/product-ordering` + the stack: clean. |
| Scoped SQS grants (T-17/AR-1) | Yes | `infra/lib/product-ordering-stack.ts`: `grantSendMessages` on the intake queue **only** to the imported CPQ-simulator role ARN (`fromRoleArn`, never a wildcard, line 422-427); `grantConsumeMessages` on queue+DLQ to the consumer only (lines 402-403); the API function carries **no** SQS grant; SSL-only deny statement on the intake queue. |
| Consumer env split per TM-PO-01 | Yes | Stack lines 360-374: the consumer RETAINS `GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT`, `GALAXY_HUB_PUBLISH_URL`, `GALAXY_CATALOG_API_URL` and carries `secretsmanager:GetSecretValue` scoped to `secret:galaxy/dev/product-ordering/m2m-client-secret*` (lines 387-392); DROPS only `GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`, `GALAXY_AUTH_AUDIENCE`, `GALAXY_VP_POLICY_STORE_ID`, `IDEMPOTENCY_TABLE_NAME`; no VP/DynamoDB grants. The import-time `auth_config()` in the consumer's env is inert (plain dataclass, no validation) — the consumer never calls `authorize()` or the idempotency gateway, so the missing vars are never read. |
| `externalId` requirement per TM-PO-02 | Yes | `domain.require_external_id_attribute` (`domain.py:289-321`): absent → permanent 400-class; mismatch → 400. Applied on the async entry (`consumer.py:111-114` → `accept._accept` step 2). The CPQ simulator sends the attribute (`simulators/cpq/src/cpq_simulator/target_client.py:225-227`). `UNIQUE(external_id)` is therefore the complete redelivery guard; `UniqueViolation` → rollback → load original → original 201-shaped result, no second order/event (`accept.py:390-409`). |
| Parameterized SQL (T-7) | Yes | `repository.py`: every statement a fixed literal with `%s` placeholders; the PATCH `SET` clause is built from the fixed `_PATCHABLE_COLUMNS` dict (identifiers are module constants); `fields=` is a post-query projection (`orders.py:219-231`), never interpolated; `state` filter is a typed column with a parameterized condition; `{id}` is a UUID path param. Security suite: `test_b_*` injection tests + `test_e_fields_projection_does_not_change_sql_text` pass. |
| No SSRF surface (T-8) | Yes | The only outbound calls are fixed stack-config URLs: catalog (`GALAXY_CATALOG_API_URL`), hub publish (`GALAXY_HUB_PUBLISH_URL`), Cognito token endpoint, JWKS, VP, Secrets Manager. No caller-supplied URL is ever fetched. The catalog client validates an absolute http(s) URL at construction and canonicalizes the version id to a UUID before any request (`catalog_client.py:85-91,123-125,136`). |
| Secrets in events/logs (T-9/T-10) | Yes | `assert_no_secrets` runs before every outbox row (py-common `events.py:291`, fail-closed, re-verified) and is re-run at the hub boundary (delivered). No durable steps in this change. Stack outputs are `ApiEndpoint` + queue URL/ARN only; the secret never enters CFN state (ComponentIdentities provisioner, delivered). |
| Authn on every route (T-1/T-4) | Yes | `tmf_handler` raises at construction without an explicit auth decision (TM-02, re-verified in `handler.py:188-198`); all 11 routes pass `auth=auth_config()`. The router's unmatched-route 404 addresses no protected data (T-4, recorded). Audience = PKCE web client + CPQ simulator M2M client id. |
| Event forgery / double-publish (T-14) | Yes | Publication only through the hub boundary with the dedicated M2M client, pinned by `productOrderingPublishBinding` (`sourceComponent == "product-ordering"`, stack lines 146-149); outbox row in the same transaction as the state change; conditional `UPDATE … WHERE published_at IS NULL` marking (`repository.py:199-202`); rejected transitions write no event (409 paths). |
| Least-privilege IAM + cdk-nag | Yes | Per-function grants exactly as design §8 (API: DSQL connect, `IsAuthorized` on the policy-store ARN, scoped `GetSecretValue`, five idempotency verbs, no SQS; consumer: DSQL + scoped `GetSecretValue` + queue/DLQ consume; migration: DSQL connect only). `GalaxyPythonFunction` adds only `AWSLambdaBasicExecutionRole` + the scoped statements. **`npx cdk synth Galaxy-dev-ProductOrdering` passes cdk-nag-clean** (suppressations carry written reasons: APIG4 handler-side auth, SQS4 internal DLQ, L1 Python 3.13, IAM4 basic role, IAM5 secret-path wildcard). |
| Admin blanket permit (T-2) | Yes | `identity-stack.ts:224-226` `adminFullAccess` requires `principal is User` + `roles.contains("admin")`; the CPQ simulator client is pinned by client id in `orderIntakeProductOrder`; cross-kind confusion default-denied (default-deny store). |

## Mechanical checks

- `npx openspec validate add-product-ordering --strict` → **valid**.
- `npm audit --omit=dev` → **0 vulnerabilities**.
- `uvx pip-audit` against the exported `uv.lock` (no dev deps) → **no known vulnerabilities**.
- `git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]"` over the change's files → clean (only the token-presence check in `m2m.py:97`).
- Security suite: 26 new tests pass (mass assignment, SQL injection, sentinel-secret leak, Cedar fail-closed 503, fields projection); full `tests/security` green (83 passed, 2 cloud-marked) per `factory/test-report.md`.
- Frontend / agents / durable executions / callback endpoints: **none in this change** (threat model §2 N/A list) — `localStorage`, CSP, `dangerouslySetInnerHTML`, tool allowlists and HMAC callback checks are not applicable.

## Findings (minor only — no fix required for PASS)

| Id | Severity | File:line | Detail |
|---|---|---|---|
| SEC-PO-M1 | minor | `services/product-ordering/src/product_ordering/catalog_client.py:86-88` | The catalog base URL accepts the `http` scheme. The URL is fixed stack configuration (never caller input — T-8 is unaffected), and dev uses an HTTPS API Gateway endpoint, but requiring `https` outside local testing would be defense-in-depth. Owner (if ever actioned): backend-developer. |
| SEC-PO-M2 | minor | `services/product-ordering/src/product_ordering/accept.py:228-235` | The revision guard loads the original order in a transaction **separate** from the acceptance transaction, so the original could reach a final state between the check and the revision-link insert (TOCTOU). Not a security defect — the caller is already authorized and the revision link is informational — but folding the guard into the acceptance transaction would close the race. Owner (if ever actioned): backend-developer. |

No board messages posted: no blocker/major findings, and both minors are
hardening notes that require no action (listed here for the record). No open
threads were addressed to `security-reviewer` (`threads --open --to
security-reviewer` → none), and the developers' review-requests (m-0289,
m-0292) named risky spots that are all covered above (shared accept path,
TM-PO-02 attribute cases, closed payloads, SQL-text safety, 409-no-event,
immediate-cancel three-row outbox, pastPONR orthogonality, `product_spec_usage`
seam shape, stack IAM/Cedar).

```handoff
status: PASS
change: add-product-ordering
stage: review-security
agent: security-reviewer
summary: Reviewed the add-product-ordering implementation against the threat model (T-1..T-24) and AGENTS.md §8.6. Every required mitigation is verified in code: fail-closed Cedar on every command route, principal-scoped idempotency, closed create/PATCH/cancel/relationship/report payloads, M2M secret confined to Secrets Manager with token-only caching and non-echoing error paths, scoped SQS grants (simulator-role SendMessage only; consumer consume-only), the TM-PO-01 consumer env/IAM split, and the TM-PO-02 required externalId attribute on the async entry. cdk synth is cdk-nag-clean, npm audit and pip-audit are clean, openspec validate --strict passes, and the 26-test security suite is green. Two minor hardening notes recorded (http scheme on the fixed catalog URL; a TOCTOU in the separate-transaction revision guard) — neither requires action.
artifacts:
  - openspec/changes/add-product-ordering/factory/review-security.md
issues: []
questions:
next: factory
```