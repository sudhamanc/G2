# ADR-0021: Per-component, transactional, append-only audit trail

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** solution-architect (factory: add-entity-audit-trail)
- **Change:** `add-entity-audit-trail` (OM-PM-95, OM-NFR-52)

## Context

Stakeholder requirement OM-PM-95 asks for a full audit trail at order, item, site and task level; OM-NFR-52 asks for an audit trail over orders, tasks, configuration and user actions. Today the platform audits only scattered slices — security operations (`identity-access`), integration-registry changes (`integration-hub`) and model-profile changes (`model-registry`), each as structured logs, not queryable business-entity history. The orchestration change stores an auditable revision diff in `orchestration_plan_revision`, but nothing answers "who changed this order item's date, and when?" at the entity level.

The change's specs (three ADDED-only deltas on `product-ordering`, `project-management`, `orchestration`) require entries that:

- are written **in the same transaction** as the state change they describe;
- are **append-only** (no update or delete operation exists anywhere);
- are **idempotent** — a duplicate submission (idempotency key / natural key) or an event redelivery never produces a second entry;
- never contain secrets, and PII-classified values are redacted (`[redacted]`);
- share one homogeneous shape (entity type/id, action, actor id + type human/system/agent, timestamp, old/new values, correlation id, order id where applicable).

Constraints from the delivered architecture (AGENTS.md §2.4, §5, §8.4): each component owns its own Aurora DSQL database with per-service migrations; state changes run in short OCC-guarded transactions with a transactional outbox row inserted on the same connection (`galaxy_common.events.OutboxWriter`); there are **no cross-database transactions**; DSQL `jsonb` columns are not indexable, so every filter field must be a typed column; consumers dedupe events on a shared DynamoDB `galaxy-event-dedupe` table (conditional PutItem claim); commands are idempotent via the Powertools-backed gateway or natural keys.

## Decision

**Each of `product-ordering`, `project-management` and `orchestration` owns an append-only `audit_record` table in its own DSQL database, and entries are inserted in the same transaction as the audited state change.** A shared module `packages/py-common` (`galaxy_common.audit`) fixes the record shape, the redaction helper and a fail-closed secret guard, so all three trails read the same way without a shared runtime dependency.

Record shape (typed columns for everything the specs filter on; `jsonb` only for non-filtered payloads):

| Column | Type | Notes |
|---|---|---|
| `id` | `uuid` PK | `gen_random_uuid()` |
| `entity_type` | `text NOT NULL` + CHECK | per-component enum (`productOrder`, `productOrderItem` / `projectSite`, `projectTask`, `raItem` / `plan`, `planItem`) |
| `entity_id` | `text NOT NULL` | the audited entity's id |
| `order_id` | `text` | typed join key where applicable (orchestration filters history by order) |
| `action` | `text NOT NULL` + CHECK | per-component vocabulary (see design) |
| `actor_id` | `text NOT NULL` | user sub, M2M client id, or agent identity; internal unauthenticated steps record the component as actor — never anonymous |
| `actor_type` | `text NOT NULL` + CHECK | `human` \| `system` \| `agent` |
| `correlation_id` | `text NOT NULL` | request/event correlation id (§8.5) |
| `old_values` / `new_values` | `jsonb NOT NULL DEFAULT '{}'` | changed fields; **never filtered on**, so jsonb is legal |
| `context` | `jsonb NOT NULL DEFAULT '{}'` | reason, revision ref, failure reason, timer context, PONR position; non-filtered |
| `recorded_at` | `timestamptz NOT NULL DEFAULT now()` | append-time; the sort key |

Indexes follow §8.4: `CREATE INDEX ASYNC` on `(entity_type, entity_id, recorded_at)` (the history query), plus `(order_id, recorded_at)` in orchestration. No update or delete code path exists; write HTTP methods are refused with a TMF-shaped `Error`.

**Redaction is applied at entry construction, before the insert**: a conservative built-in classification list (contact and identity fields — telephone, contact name, identity document fields) replaces both old and new values with `[redacted]`; the same fail-closed pattern as the outbox's `assert_no_secrets` runs before any row is written. When the party-enrichment change (#9) delivers field classifications, the list becomes data-driven; until then the built-in list is the spec-sanctioned default (proposal Assumptions).

**Dedup needs no new machinery.** Sync and async intake already share one idempotent handler (§8.2): a replayed submission is answered from the idempotency store and never re-enters the transaction, so no second entry exists. Orchestration event redelivery is stopped by the coordinator's existing `{consumer}#{eventId}` claim on `galaxy-event-dedupe`; the audit row commits only inside the OCC-guarded transition transaction, so even a forced reprocess of an already-applied transition is a state-guard no-op with no audit row. Two independent layers satisfy "redelivery MUST NOT duplicate".

## Consequences

- **Positive:** atomicity and idempotency come free from machinery the delivered services already run (transactional outbox pattern, OCC retries, dedupe claims, idempotency gateway). No new service, no new always-on cost, no new event type. The homogeneous shape lives in one shared library, so any trail reads the same way and MCP tools can render entries uniformly.
- **Positive:** append-only is structural — there is no write path in code, contract or DDL — so the "entries cannot be modified or deleted" scenario holds by construction.
- **Negative:** the `audit_record` DDL is replicated three times (once per component migration set). Accepted: components never share a database, and the shape is fixed by the shared library, not by copy-paste drift.
- **Negative:** cross-component narratives (order → site → task) require joins on typed keys (`order_id`, site id) across components at read time, not one SQL query. Accepted: the specs query per component; the demo story drills level by level.
- **Risk:** unbounded append-only growth. Showcase volumes are tiny (≤ 10^6 rows total); retention/archival (OM-NFR-53, 7-year target) is a deferred operational change. Mitigation recorded in the change's design Risks.

## Alternatives considered

1. **Single cross-component audit service/table.** Rejected: no component owns "audit" as a capability (§2.1 boundaries), there are no cross-database transactions so a shared store cannot commit atomically with a state change, and it would add a network hop and a new failure domain to every write path.
2. **Event-sourced projection (rebuild trails from domain events).** Rejected: the specs require same-transaction writes and redaction at write time; an event-fed projection would need the same outbox machinery plus a projector, and domain events deliberately do not carry full old/new field values or actor identity. It also cannot serve the synchronous-history read without lag.
3. **Audit entries in DynamoDB.** Rejected: cannot commit atomically with the DSQL state change — it would be a dual-write needing a saga, the opposite of the required guarantee.
4. **Structured logs only (extend today's scattered approach).** Rejected: logs are not queryable per entity with TMF630 paging, cannot enforce redaction-at-rest the same way, and the Studio cockpit's audit-trail requirement needs an API, not log queries.