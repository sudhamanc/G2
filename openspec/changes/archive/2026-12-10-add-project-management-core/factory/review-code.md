# Code review — add-project-management-core

**Reviewer:** code-reviewer · **Date:** 2026-12-08 · **Scope:** build: infra group 7 + backend rework (lld-1/lld-2/lld-3) on `change/add-project-management-core`

## Verdict

**PASS** — no blocker or major findings. 8 follow-up findings (3 minor, 5 nit) are listed below for tracking; none blocks release.

## Summary

The delivered component matches the design (D1–D12) and the spec delta closely. Verified against AGENTS.md §8 and the threat sketch T1–T12:

- **Cedar PM scoping (T1/T2):** all 16 operations are gated — the five collection reads make one `readProjectData` collection decision plus the PM row-filter (`WHERE customer_external_id = ANY(%s)`, empty assignment → zero rows, fail closed); the five direct gets and all six writes make per-item decisions with `target_customer`; a PM filtering by an unassigned customer (or an unknown sub-resource project) gets a 403 with no data; VP outage maps to 503 `PolicyServiceUnavailable` via the delivered fail-closed `policy.authorize` helper. `test_reads.py` / `test_writes.py` assert the 403-no-data and 503 branches.
- **Party-account customer resolution (D12/lld-1):** `party_client.py` resolves via `resolveReferenceByExternalId` (lowercase `customer`, matching the delivered service), uses the resolved canonical `externalId` + `name`, and treats 404/409/5xx/timeout/transport errors as transient (→ redelivery → DLQ) — never a phantom project. The named-Client `readPartyData` Cedar grant (lld-2, `projectManagementResolveReferenceClient`) pins the PM M2M client only. Tests cover unregistered/ambiguous/malformed resolution.
- **Event-fed projection (T5/T6/T9):** events are triggers only (M2M read-back of the current order, no cache); dedupe on `detail.data.eventId` before any side effect with claim release on transient failure; the jeopardy seam validates the pinned payload before applying and recomputes milestone jeopardy from projection rows, never from the raw signal; outbox rows are returned by the work function and published post-commit only (aborted attempts never publish).
- **Repository / DSQL (§8.4):** parameterized SQL only (no f-string/concatenation with values); guarded status updates (`UPDATE … WHERE status = %s` + rows-affected); bounded lost-race retry (3 attempts) on `UniqueViolation` with SELECT-first re-read; typed columns for every filtered/sorted field; `CREATE INDEX ASYNC`; `text`+CHECK enums; outbox parity test proves the `project_outbox` DDL mirrors py-common `OUTBOX_DDL` statement-for-statement.
- **16-op API (TMF630):** paging with `X-Total-Count`/`X-Result-Count`, `fields=` post-query projection with an allow-list (unknown → 400), closed Pydantic create/patch models (`extra="forbid"` + deterministic non-patchable-key 400), `Idempotency-Key` required on all six commands (missing → 400 `MissingIdempotencyKey`), TMF `Error` shapes, 404 naming the id, exactly 16 routes (pinned by `test_exactly_sixteen_contracted_operations` — the #7 boundary is hard: no appointment/report surface).
- **Five events (D10):** correct `galaxy.project-management.<EventType>` types, subject = resource id, `correlationid` always, `orderid` where an order tie exists, `assert_no_secrets` via the delivered `OutboxWriter`, same-transaction outbox write, post-commit publish with sweeper recovery, conditional `published_at` mark.
- **M2M token provider:** secret read from Secrets Manager at run time, never logged/cached/returned; error paths name only the exception type (test asserts a sentinel secret never appears in the message); token (not secret) cached 55 min.
- **Infra:** per-function least-privilege IAM (consumer has no `IsAuthorized`, no idempotency table; router has no SQS), named-Client publish binding (T8), queue policy EventBridge-only + TLS deny, ESM batch 10 + `ReportBatchItemFailures`, `GALAXY_OUTBOX_TABLES += project_outbox`, additive Identity/ComponentIdentities/PartyAccount entries, cdk-nag acknowledgments with written reasons, deploy order documented.
- **Verification run during review:** `uv run pytest` 198 passed; `ruff check` clean; `mypy --strict` clean; `npx openspec validate --strict` valid; Redocly lint valid (4 non-blocking `security-defined` warnings on the *consumed* product-ordering channel operations).

## Findings

All minor/nit — follow-up, not release-blocking.

### RC-1 · minor · merge-patch `null` conflated with "absent" — `dueDate` can never be cleared
- **File:** `services/project-management/src/project_management/writes.py:119-155, 420, 452-454, 584, 616-618`
- **Problem:** The contract declares `dueDate: type: [string, "null"]` on `RaItemPatch` and `ProjectTaskPatch` (merge-patch semantics: `null` clears the field). The Pydantic models use `dueDate: str | None = None`, which cannot distinguish "key absent" from "key null", and the handlers do `due_date if body.dueDate is not None else current.get("due_date")` — so `PATCH {"dueDate": null}` is silently ignored and the due date is retained. The same conflation affects `description` (contract: non-nullable `string`, so `null` should be a 400; the handler silently accepts and ignores it).
- **Why it matters:** a documented patchable operation is a silent no-op against the contract; a PM cannot clear a due date.
- **Suggested fix:** use `model_fields_set` (or `model_dump(exclude_unset=True)`) to distinguish absent from explicit null; clear on null, 400 on null for non-nullable fields.
- **Owner:** backend-developer

### RC-2 · minor · dedupe claim is lost on a hard Lambda kill (at-least-once gap)
- **File:** `services/project-management/src/project_management/consumer.py:98-133, 267-306`
- **Problem:** `_claim_or_skip` writes the dedupe claim **before** processing; `_release_claim` runs only on a caught exception. A hard timeout/kill between claim and commit (batch 10 × worst-case downstream latency can exceed the 60 s consumer timeout) leaves the claim in place for its 7-day TTL; the redelivered copy is then acked as a duplicate and the projection update is silently lost.
- **Why it matters:** a lost `ProductOrderCreateEvent` with no subsequent event for that order means the project is never created until the next order/state change. The idempotent find-or-create already makes reprocessing safe, so the pre-claim only adds the loss window.
- **Suggested fix:** claim **after** successful commit (dedupe still prevents double-apply of completed events), or use a short claim lease that expires before redelivery. Note: the same pattern is delivered in service-ordering — a platform-wide follow-up, not unique to this component.
- **Owner:** backend-developer

### RC-3 · minor · jeopardy signal for an order not yet linked is permanently acked
- **File:** `services/project-management/src/project_management/projection.py:394-401`
- **Problem:** `apply_jeopardy` raises `NOT_FOUND` (→ `is_permanent` → ack) when the order is "not linked to a project". An **out-of-order** jeopardy signal (arriving before the order's create event is processed) is therefore permanently discarded, even though the order may exist and be linked moments later. The design's permanent class is "an order that no longer exists" — the code cannot distinguish "not yet linked" from "never linked".
- **Why it matters:** a lost jeopardy signal means the milestone never shows jeopardy. The seam is inert until orchestration (skeleton #6) ships, so this is a follow-up to settle **before** that change goes live — together with extending the hub delivery registration (currently `component=product-ordering` only, so `galaxy.orchestration.*` events never reach this queue at all).
- **Suggested fix:** classify "not linked" as transient (redelivery → DLQ, the designed operator-redrive path) or re-check after a bounded wait; coordinate the queue-registration extension with skeleton #6.
- **Owner:** backend-developer

### RC-4 · nit · `ensure_project` updates order state but not existing item states
- **File:** `services/project-management/src/project_management/projection.py:242-263`
- **Problem:** `find_or_create_order` refreshes an existing order's `order_state`, but `find_or_create_order_item` does not update existing item rows, and milestone achievement is only re-evaluated in `refresh_rollup`. A late-redelivered create event after the order progressed can leave `project_order.order_state` and `project_order_item.state` transiently inconsistent (self-heals on the next state-change event; the harmful case needs the completion event lost as well).
- **Suggested fix:** run `refresh_rollup` on the create-event path too (it is idempotent), or update item states inside `ensure_project`.
- **Owner:** backend-developer

### RC-5 · nit · stale `Customer` casing in infra comments (build-2 fix missed them)
- **File:** `infra/lib/project-management-stack.ts:88, 483`
- **Problem:** both docstrings write the resolution path as `reference/Customer/{externalId}` (capital C), but the delivered party-account service and `party_client.py` accept only lowercase `customer` (design.md was corrected in f90cffc; these comments were not). Risk: a future agent "fixes" the working code to match the stale comment.
- **Suggested fix:** correct the two comments to lowercase `customer`.
- **Owner:** devops-engineer

### RC-6 · nit · `reads.py` docstring claims "M2M sees all" — Cedar denies M2M reads
- **File:** `services/project-management/src/project_management/reads.py:15-16` (+ `infra/lib/project-management-stack.ts:327`)
- **Problem:** the docstring says "admins and M2M clients see all", but the delivered Cedar set requires `principal is User` for `readProjectData`, so the M2M client (which is in `GALAXY_AUTH_AUDIENCE`) gets 403 on every read. The behavior matches the design's policy set; only the docstring (and the audience inclusion's purpose) is misleading.
- **Suggested fix:** correct the docstring; if M2M reads are not intended, note why the M2M client is in the audience (future agent/MCP surface) or drop it.
- **Owner:** backend-developer

### RC-7 · nit · N+1 reads in the list handlers
- **File:** `services/project-management/src/project_management/reads.py:497-517, 425-440`
- **Problem:** `list_milestones` opens a second transaction issuing one `get_order_id_by_row` per milestone row; `list_project_sites` issues 2+ queries per site for `services[]`. Bounded by `limit` (≤ 1000), but a single `IN`/join query would do.
- **Suggested fix:** batch the order-id and order-item lookups per page.
- **Owner:** backend-developer

### RC-8 · nit · private-symbol usage across module boundaries
- **File:** `services/project-management/src/project_management/reads.py:38` (`from galaxy_common.db import _rows_of`), `writes.py:201` (`reads._project_customer`)
- **Problem:** importing/calling private symbols couples this service to py-common internals and across handler modules.
- **Suggested fix:** promote a public helper in py-common (or a local wrapper) and a public `project_customer()` in reads.
- **Owner:** backend-developer

## What was done well

- The D12 rework is exactly right: resolving the customer through party-account turns a silently mis-scoped phantom project into a visible, retried failure — and the named-Client Cedar grant closes the deny-everything dead-letter path.
- Threat-sketch mitigations are carried faithfully and are *testable*: 403-no-data, 503 fail-closed, terminal-409, lost-race join, dedupe-ack, batch isolation, and the exactly-16-ops boundary all have dedicated behavioral tests (not implementation tests).
- The pure domain module (state machines, roll-ups, jeopardy validation, error factories) keeps the handlers thin and the rules unit-testable; the repository is uniformly parameterized with guarded updates.
- Secret hygiene is proven by test (sentinel never echoed), and the outbox parity test prevents DDL drift.
- Infra least-privilege per function, named-Client publish binding, and written cdk-nag acknowledgment reasons are exemplary.

## Follow-up note for the factory

When skeleton #6 (`add-orchestration`) lands, two things must be coordinated with this component (RC-3): extend the hub delivery registration beyond `component=product-ordering` so jeopardy signals actually reach the queue, and settle the "not yet linked" classification. Neither is a defect in this change — the design explicitly pins the seam as inert until then.

```handoff
status: PASS
change: add-project-management-core
stage: review-code
agent: code-reviewer
summary: Code review of the project-management core (infra group 7 + backend rework) is clean: Cedar PM scoping is fail-closed on all 16 ops, party-account resolution never yields a phantom project, the projection treats events as triggers with dedupe and a validated jeopardy seam, SQL is parameterized with guarded updates, and the five events follow the envelope contract with outbox parity. 198 unit tests, ruff, mypy --strict, openspec --strict and Redocly lint all verified green during review. 8 follow-up findings (3 minor, 5 nit) — none release-blocking; the most substantive is the merge-patch null/dueDate conflation (RC-1).
artifacts:
  - openspec/changes/add-project-management-core/factory/review-code.md
issues: []
next: factory
```
