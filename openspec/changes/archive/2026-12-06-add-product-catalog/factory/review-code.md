# Code Review — add-product-catalog

**Stage:** review-code · **Agent:** code-reviewer
**Reviewed:** branch `change/add-identity-access` @ `79fdeba` (whole change: `services/product-catalog/**`, `infra/lib/product-catalog-stack.ts`, the additive `infra/lib/event-hub-stack.ts` change, `infra/lambda/product-catalog-{migrations,seed}/`, `contracts/openapi|asyncapi/product-catalog.yaml`, `scripts/smoke-test.mjs`, `infra/bin/galaxy.ts` wiring)
**Oracle:** `openspec/changes/add-product-catalog/specs/product-catalog/spec.md` (8 requirements / 28 scenarios), `design.md` (D1–D10 + LLD §1–§7), `contracts/openapi/product-catalog.yaml`, `contracts/asyncapi/product-catalog.yaml`, `factory/threat-model.md` (TM-01/02/03), `docs/adr/0003-per-component-m2m-publisher-identity.md`, AGENTS.md §8, the delivered identity-access / event-hub house patterns.
**Verification runs (this review, all green):** product-catalog unit **189 passed**; contract suite **91 passed** (Schemathesis, `derandomize`); infra jest product-catalog **20/20** and event-hub **20/20**; `ruff check` + `mypy --strict` on `services/product-catalog` clean; root `npm run lint` all 14 workspaces pass (board m-0067 closed — replied m-0072).

## Verdict: PASS

No blockers, no majors. The implementation is faithful to the spec delta, the design (D1–D10, §1–§7) and both contracts; the three threat-model findings (TM-01/02/03) are verifiably closed in code; the DSQL, idempotency, outbox and IAM rules of AGENTS.md §8 are respected. Seven findings — three minors and four nits — are listed for follow-up; none blocks the deploy stage.

## Summary

- **Correctness vs specs:** all 28 scenarios have a real code path (27 proven by passing tests per `factory/test-report.md`; scenario 13's listener leg is deploy-gated by design, Migration Plan step 0). The lifecycle state machine (`domain.ALLOWED_TRANSITIONS`, retired terminal), versioning (version-as-row, `UNIQUE(family_key, version_number)`, `max+1` inside the INSERT transaction, `UniqueViolation → 409 AlreadyProcessed`), the delete guard (non-active + unreferenced, both checked in the same transaction as the delete, children removed explicitly with no FK-cascade reliance) and the typed-characteristic / link-shape validation (every 400 names the offending characteristic/key) all match design §2–§3 exactly.
- **TMF630 / contracts:** `id`/`href`/`@type` on every resource; `offset`/`limit` with `X-Total-Count`/`X-Result-Count`; `fields=` as a post-query projection allow-list (never reaches SQL text — verified in `repository.py`); `PATCH` with `application/merge-patch+json`; the TMF `Error` schema on every failure path (the `TmfError` model has no field that can carry exception text). The OpenAPI/AsyncAPI contracts match the implementation, including the closed create/update payloads (`additionalProperties: false` ↔ Pydantic `extra="forbid"`), `Idempotency-Key` required on create/serviceLink and optional on item ops, and the envelope invariants (`subject` = version id, `correlationid` required, `orderid` absent, `data.eventId` == envelope `id` == outbox row id). No hand-edited generated models (none exist yet — the api-clients seam is change 9).
- **TM-01 (merge-patch allowlist):** implemented exactly as the threat-model resolution requires — `MUTABLE_FIELDS`/`IMMUTABLE_AFTER_CREATION` in `domain.py`, unknown-key rejection via `extra="forbid"` **before** the state-based 409s (tests prove `{familyName}`/`{version}` → 400 on draft *and* active, never 409, never applied), null values → 400, arrays replaced wholesale, content edits gated to draft/test, `lifecycleStatus` the only patch allowed on active.
- **TM-02 (publish binding):** the stack interpolates the provisioner's `ClientId` output token into the `CfnPolicy` definition (the `DemoPublishBinding` precedent); jest asserts the policy texts. Real-Cedar proof remains a deploy-stage check (task 9.2) — correctly deferred, not skipped.
- **TM-03 (correlation bound):** the router rejects `X-Correlation-Id` > 128 with a TMF 400 before dispatch, on every route; the contract carries `maxLength: 128` and documents the 400 on all six operations (D-1 fix).
- **Events / outbox (ADR-0001/0003):** exactly one `ProductSpecificationStateChangeEvent` per successful transition, outbox row written in the **same** `db.transaction` as the `lifecycle_status` UPDATE (`OutboxWriter`, `assert_no_secrets` fail-closed), published after commit via `HubPublisher` with the dedicated M2M token (secret only in Secrets Manager, read at run time by `m2m.py`, never logged/cached/returned), conditional `published_at` mark, publish failure absorbed (200 unaffected, `PublishFailures` metric, sweeper recovers — no retry in the API path, retry ownership layered per §2.4). Zero events on rejected transitions and on creation. `product_catalog_outbox` is derived statement-for-statement from py-common's `OUTBOX_DDL` (parity test) and added to the sweeper registry additively.
- **DSQL rules (§8.4):** every statement a fixed literal with `%s` placeholders (verified across `repository.py`); `CREATE INDEX ASYNC` one-per-file; text+CHECK enums (no `CREATE TYPE`); `jsonb` (`value_constraints`) never filtered or indexed; no `TRUNCATE`/temp tables; sequences N/A; OCC retry via the delivered `db.transaction` (5 attempts, jittered, exhaustion → 503, never a silent double-write).
- **Idempotency (§8.2):** create/serviceLink `IdempotencySpec(required=True)`; item ops `required=False` with GET bypassing the gateway (ICA-13); principal-scoped keys via the delivered gateway; failed commands do not consume their key (the decorator deletes IN_PROGRESS on any exception — verified in `handler.py`/`idempotency.py`).
- **Code quality (§8.5):** typed everywhere (`mypy --strict` clean), Pydantic v2 at the boundary, Powertools logger/tracer/metrics, no `print`, thin handlers (parse → domain → repository → map), correlation id propagated end to end (router bound-check → `tmf_handler` context → event envelope), clean module boundaries (`domain` pure, `repository` SQL-only, `deps` injectable seams), no dead code or leftover TODOs.
- **CDK / IAM:** one stack, tagged, us-east-2, no VPC, no always-on resources, no banned services; cdk-nag findings acknowledged with written reasons; least-privilege per function — **all five idempotency verbs** (m-0015 lesson applied), `IsAuthorized` on the policy store's actual ARN (never a hand-built string), `GetSecretValue` scoped to the product-catalog secret path, DSQL connect on the cluster ARN, **no `events:PutEvents`** (the hub boundary is the only write path, ADR-0001); `GALAXY_POLICY_FORCE_FAIL` never set. The event-hub change is additive only (a code-level `apiEndpoint` exposure + the `GALAXY_OUTBOX_TABLES` registry entry), jest-asserted.
- **Tests:** behavior-asserting (status + body shape + stored rows + envelope fields), error paths covered (400/401/403/404/409/503 branches, publish-failure leg, VP-outage fail-closed), deterministic (`derandomize=True`, two identical contract runs), 96% line coverage on the changed package. No signs of tests written to pass.

## Findings

### rc-1 — minor — `fields=` validated **after** the mutation is applied on PATCH / serviceLink

- **File:** `services/product-catalog/src/product_catalog/specifications.py:542` (`update_specification`), `:607` (`add_service_link`)
- **Problem:** both handlers read `fields` from the query and call `parse_fields` **after** the mutation transaction has committed (and, for PATCH, after the event has been published). A request carrying an unknown `fields=` attribute (e.g. `PATCH …?fields=bogus`) applies the change, publishes the transition event, and *then* answers 400 — the client is told the request failed while it succeeded. `get_specification` (`:380`) and `list_specifications` (`:361`) validate `fields` **before** any work, which is the correct pattern already present in the same file.
- **Why it matters:** a 400-after-apply is a wrong error-model outcome (the design's error model lists "unknown `fields=` attribute" as a 400 cause, and a 400 must mean nothing was stored/changed). Impact is bounded — `fields=` is not a documented parameter on the item/serviceLink operations in the contract (only list/get carry it), so reaching this needs a client sending an undocumented query parameter — but the fix is one line moved.
- **Suggested fix:** call `parse_fields(request)` at the top of `update_specification` and `add_service_link` (before `_load_spec`/the transaction), as `get_specification` does; add a unit test `PATCH …?fields=bogus → 400 with the stored version unchanged`.
- **Owner:** backend-developer

### rc-2 — minor — post-mutation reload race answers a contained 500 instead of 404

- **File:** `services/product-catalog/src/product_catalog/specifications.py:538-547` (`update_specification`), `:603-612` (`add_service_link`)
- **Problem:** after the mutation commits, the response body is built from a **second** transaction reloading the spec: `spec_to_resource(updated or {}, …)`. If the version is deleted concurrently between the commit and the reload, `updated` is `None`, `updated or {}` is `{}`, and `spec_to_resource` raises `KeyError: 'id'` — contained by `tmf_handler` as a 500 for a request whose mutation actually succeeded.
- **Why it matters:** rare (requires a concurrent DELETE in the same instant), and the failure is contained (no internal detail leaks), but the correct outcome for a vanished resource is a TMF 404, and a 500 on a successful mutation is a wrong error-model outcome. The same pattern exists in both handlers.
- **Suggested fix:** when the reload returns `None`, raise `TmfApiError(TmfErrorKind.NOT_FOUND)` (or return the resource built from the pre-mutation state plus the applied patch); add a unit test with a fake whose second load returns `None`.
- **Owner:** backend-developer

### rc-3 — minor — contract over-promises the correlation-id echo for 65–128-char values

- **File:** `contracts/openapi/product-catalog.yaml:555-568` (`CorrelationId` parameter) vs `packages/py-common/src/galaxy_common/observability.py:52` (`CORRELATION_ID_RE = ^[A-Za-z0-9._-]{1,64}$`)
- **Problem:** the contract bounds `X-Correlation-Id` at `maxLength: 128` and promises "the same value is returned in the `X-Correlation-Id` response header … and set as the event's `correlationid` extension". The delivered py-common validation (inherited by every component) accepts only ≤ 64 chars of `[A-Za-z0-9._-]`; a 65–128-char value passes the router's TM-03 bound, is then **silently replaced** by a freshly generated UUID inside `resolve_correlation_id`, and the response header / event envelope carry a value the caller never sent. The design acknowledges the delivered validation ("enforced alongside"), but the contract text does not.
- **Why it matters:** a client correlating its own id against the response header or the event envelope gets a mismatch for values in the 65–128 window, with no error. The behavior is platform-wide (identity-access and event-hub share it), so this is a contract-wording defect, not a product-catalog code defect.
- **Suggested fix:** either align the contract's `maxLength` with the delivered 64-char bound (and say so), or soften the description ("values that fail the platform's correlation-id validation are replaced with a generated id"). A platform-wide bound alignment (py-common vs contract) is a factory-scheduled follow-up, not this change's to make unilaterally.
- **Owner:** technical-designer (contract wording); factory to schedule any py-common bound change

### rc-4 — nit — empty `offset=` / `limit=` silently coerce to the defaults

- **File:** `services/product-catalog/src/product_catalog/specifications.py:141-147`
- **Problem:** `?offset=` / `?limit=` (present-but-empty) evaluate `"" or 0` / `"" or 50` and return 200 with the default page, although the contract types both as `integer` with minimums — an empty value is a schema violation. The D-2 fix (`f7a46dd`) established the house rule that a schema-violating filter value is rejected with 400 (the empty `name` filter now is); paging is inconsistent with it.
- **Suggested fix:** reject an empty `offset`/`limit` value with 400 `InvalidInput`, mirroring the `name`-filter check; one unit test each.
- **Owner:** backend-developer

### rc-5 — nit — `fields=` allow-list admits nested member names the projection cannot honour

- **File:** `services/product-catalog/src/product_catalog/specifications.py:71-102` (`_ALLOWED_FIELDS`), `:181-193` (`apply_fields`)
- **Problem:** the allow-list includes nested members (`valueType`, `role`, `min`, `max`, `allowedValues`, …), but `apply_fields` projects **top-level keys only**. `fields=valueType` is accepted and has no effect; `fields=characteristics` returns the whole array (no sub-projection). The contract's `Fields` description ("allow-list is every attribute … including nested members") is ambiguous about this.
- **Why it matters:** low — no spec scenario requires nested projection, and the collection listing never carries children at all. But a client selecting a nested member silently gets nothing, which is the same "client assumes a key applied" class TM-01 closed for PATCH.
- **Suggested fix:** document the semantics in the contract (nested member names are accepted only alongside their parent attribute; projection is top-level), or drop the nested names from the allow-list and reject them with 400 like any unknown attribute.
- **Owner:** technical-designer (contract wording) / backend-developer (if the allow-list narrows)

### rc-6 — nit — `psycopg` imported without being a declared dependency

- **File:** `services/product-catalog/src/product_catalog/specifications.py:31` (`import psycopg` for `psycopg.errors.UniqueViolation`); `services/product-catalog/pyproject.toml` declares only `galaxy-common`
- **Problem:** same class as the event-hub review nit (`subscriptions.py:37`): `psycopg` is a transitive dependency via `galaxy-common`, not declared in the component's `pyproject.toml`. It works (the uv lock pins it, mypy resolves it) but the component's dependency surface is implicit.
- **Suggested fix:** add `psycopg[binary,pool]>=3.3,<4` to `services/product-catalog/pyproject.toml` dependencies (or wrap the `UniqueViolation` mapping in `galaxy_common.db`/`tmf.map_exception`, which already maps it — the handler could let `map_exception` do the work and drop the import).
- **Owner:** backend-developer

### rc-7 — nit — duplicate service links and unstable list ordering

- **File:** `services/product-catalog/src/product_catalog/repository.py:421-423` (`add_service_link`), `:127` (`_LIST_ORDER_BY`)
- **Problem:** (a) `add_service_link` inserts unconditionally — the same reference+role can be linked repeatedly, accumulating duplicate rows (no unique constraint on `(specification_id, service_specification_id, role)`; the contract does not prohibit duplicates, and the design specifies no dedupe). (b) The collection orders by `created_at` alone with no tiebreaker; two versions created in the same transaction share a timestamp, so `offset`/`limit` paging across them can repeat or skip an item.
- **Why it matters:** showcase scale makes both cosmetic; recorded so change 2 (which adds link existence checking) and any future paging consumer see them.
- **Suggested fix (optional):** a `UNIQUE` guard or an idempotent get-or-insert on the link, and `, id` appended to the order-by.
- **Owner:** backend-developer

## What was done well

- **The TM-01 closure is real, not decorative:** the mutable-field allowlist lives in one place (`domain.py`), the unknown-key check runs before the state 409s exactly as the threat-model resolution demands, and the tests prove the hard cases (`{familyName}`/`{version}` → 400 on draft *and* active, never 409, never applied; create payload closed the same way; Schemathesis exercises `additionalProperties: false` on both schemas).
- **The event path is textbook outbox:** same-transaction row write, post-commit publish, conditional mark, failure absorbed with a metric, sweeper recovery, `assert_no_secrets` fail-closed, and the event carries the *post-patch* name when a content edit and a transition share one PATCH — a detail most implementations get wrong.
- **The m-0015 lesson was applied proactively:** all five idempotency verbs, `IsAuthorized` on the policy store's actual ARN, and the design's mandate of a real-AWS command check before "done" (task 7.2/9.2, correctly marked pending rather than skipped).
- **Seams are honest:** `product_spec_usage` has no writer yet and the delete guard reads it today; the service-link existence check is deferred to change 2 with the validation hook point documented; the contract is kept strictly TMF-conformant so it doubles as the future MCP tool surface. Nothing is stubbed silently.
- **The additive event-hub change is exactly additive** (a code-level `apiEndpoint` exposure + one registry entry), jest-asserted, with the sweeper's regex validation inherited unchanged.

## Board

- **m-0067** (root lint blocks `infra:check`): verified resolved — root `npm run lint` passes all 14 workspaces (fix `1e9dfe9`); replied in-thread (m-0072).
- No open challenge or red-flag targets this change's inputs; m-0064 (stale architecture brief) and m-0066 (root pytest recursion) are factory-scheduled hygiene items outside this review's scope.

```handoff
status: PASS
change: add-product-catalog
stage: review-code
agent: code-reviewer
summary: The TMF620 product-catalog implementation is faithful to the spec delta (28 scenarios), the design (D1–D10), both contracts and the AGENTS.md §8 standards: TMF630 conventions, the enforced lifecycle, versioning, the TM-01 merge-patch allowlist (verified in code and tests), the transactional outbox with post-commit hub publication (ADR-0001/0003), parameterized DSQL, and least-privilege IAM with all five idempotency verbs. All verification runs are green (189 unit, 91 contract, 40 infra jest, ruff/mypy clean). No blockers or majors; three minors and four nits are listed for follow-up, none deploy-blocking.
artifacts:
  - openspec/changes/add-product-catalog/factory/review-code.md
issues:
  - id: rc-1
    severity: minor
    owner: backend-developer
    detail: specifications.py:542/:607 — update_specification and add_service_link validate fields= AFTER the mutation transaction commits (and after the event publishes), so PATCH …?fields=bogus applies the change and then answers 400. Move parse_fields to the top of both handlers (the get_specification pattern at :380) and add a regression test.
  - id: rc-2
    severity: minor
    owner: backend-developer
    detail: specifications.py:538-547/:603-612 — the post-mutation reload uses spec_to_resource(updated or {}); a concurrent delete between commit and reload makes updated None and raises KeyError → contained 500 for a successful mutation. Raise 404 (or build the body from the pre-mutation state) when the reload returns None.
  - id: rc-3
    severity: minor
    owner: technical-designer
    detail: contracts/openapi/product-catalog.yaml:555-568 promises the caller's X-Correlation-Id is echoed and carried into the event, but the delivered py-common CORRELATION_ID_RE bounds it at 64 chars — values of 65–128 pass the router's TM-03 bound and are silently replaced with a generated id. Align the contract wording (or bound) with the delivered validation; a platform-wide alignment is a factory-scheduled follow-up.
  - id: rc-4
    severity: minor
    owner: backend-developer
    detail: specifications.py:141-147 — empty ?offset=/?limit= silently coerce to the defaults (200) although the contract types them as integers with minimums; inconsistent with the D-2 empty-name-filter 400 precedent. Reject empty paging values with 400.
  - id: rc-5
    severity: nit
    owner: technical-designer
    detail: specifications.py:71-102/:181-193 — the fields= allow-list includes nested member names (valueType, role, min, max, …) but the projection is top-level only, so selecting a nested member is accepted with no effect. Document the semantics or narrow the allow-list.
  - id: rc-6
    severity: nit
    owner: backend-developer
    detail: specifications.py:31 imports psycopg, which is a transitive (undeclared) dependency of services/product-catalog — same class as the event-hub review nit. Declare it in pyproject.toml or let galaxy_common.tmf.map_exception do the UniqueViolation mapping.
  - id: rc-7
    severity: nit
    owner: backend-developer
    detail: repository.py:421-423 allows duplicate service links (no unique guard); repository.py:127 orders the collection by created_at alone (no tiebreaker), so paging can repeat/skip same-timestamp rows. Cosmetic at showcase scale; recorded for change 2 and any paging consumer.
questions:
next: factory
```