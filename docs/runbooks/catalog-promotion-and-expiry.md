# Runbook: catalog promotion, expiry sweep and the audit trail

Covers the governance surface delivered by
`add-catalog-effective-dates-and-promotion` for **product-catalog** and
**service-catalog** (identical mechanics; service-catalog adds the
`sourceType: decompositionRule` source and the sweep reference-guard).

- Design: [`design.md`](../../openspec/changes/archive/2026-12-21-add-catalog-effective-dates-and-promotion/design.md)
  › Workflows A/B/C, › Error model, › Configuration
- ADRs: [0026](../adr/0026-catalog-environments-and-approved-promotion.md)
  (environments + approved promotion),
  [0027](../adr/0027-catalog-expiry-sweep-scheduled-retirement.md)
  (scheduled expiry retirement)
- Component READMEs:
  [`services/product-catalog/README.md`](../../services/product-catalog/README.md),
  [`services/service-catalog/README.md`](../../services/service-catalog/README.md)

## 1. The promotion lifecycle

```mermaid
stateDiagram-v2
    [*] --> pendingApproval: POST /promotionRequest (Idempotency-Key required)
    pendingApproval --> promoted: approve (admin, not the requester)
    pendingApproval --> rejected: reject (admin, not the requester, reason required)
    pendingApproval --> cancelled: cancel (requester only)
    promoted --> rolledBack: rollback (author role, most recent only, reason required)
    rejected --> [*]
    cancelled --> [*]
    rolledBack --> [*]
```

1. **Create** — a `catalogManager` (product specs) / `serviceDesigner`
   (service specs, decomposition rules) raises a promotion for a version that
   is **`active`** in `dev` (or `test`) to the **next** environment only
   (`dev → test`, `test → prod`). The source's content is pinned at creation
   (active versions are immutable); one pending request per family.
2. **Approve / reject** — platform-admin only (`approveCatalogPromotion`;
   there is deliberately **no permit policy** — admins ride the
   `adminFullAccess` blanket, every other role implicit-denies 403). The
   approver **must not be the requester**. Approval applies the promotion
   **atomically in one DSQL transaction**: the version is copied into the
   target environment directly `active` (children verbatim, new UUIDs), the
   target's active predecessor is retired and recorded as the rollback point,
   audit + outbox rows written. Any failure aborts everything — the request
   stays `pendingApproval` and the target is unchanged.
3. **Rollback** — undoes the **most recent** promotion per `(family, target
   environment)`, once, with a non-empty reason: the rollback point goes back
   to `active` and the applied version to `retired` in one atomic
   transaction. With no rollback point (the family's first promotion in that
   environment) the applied version is retired only — the family is left with
   **no `active` version** in the target environment until the next promotion.

### Why self-approval is a 409, not a 403

Approval authorization is two-layered: Cedar decides *whether you may approve
at all* (admin only — a non-admin gets `403 Forbidden`), and the application
decides *whether you may approve **this** request* — the requester-vs-approver
comparison happens after the Cedar decision, because Cedar cannot see the row.
An admin who raised their own request therefore passes authorization but hits
`409 SelfApprovalDisallowed` (and the same check guards self-rejection). The
request stays `pendingApproval`; a different admin can still approve it.

### Why `retired` is terminal for clients, yet rollback re-activates internally

The delivered lifecycle rule "`retired` is terminal" governs **client PATCH
transitions** — no API caller can PATCH a retired version back to `active`.
Rollback's re-activation is a different mechanism: an **internal,
state-guarded promotion operation** (`UPDATE ... SET lifecycle_status =
'active' WHERE id = $1 AND lifecycle_status = 'retired'`) executed inside the
rollback transaction under the `rollbackCatalogPromotion` action. The
client-facing state machine is untouched; the swap is conditional and
0-rows-pinned (see TM-03 below), so it can never resurrect a version out of
band.

## 2. Expiry sweep

A scheduled Lambda per catalog (`product_catalog.sweep.handler`,
`service_catalog.sweep.handler`) runs on EventBridge Scheduler
(`galaxy-dev-<component>-expiry-sweep`, default `rate(15 minutes)`) and
retires every `active` version whose `validTo` has passed:

- **Selection** is keyset-paginated (`lifecycle_status = 'active' AND
  valid_to IS NOT NULL AND valid_to <= now()`, batches of 500).
- **Per candidate, one small transaction**: a conditional
  `active → retired` update — **0 rows means skip** (a re-run, an overlapping
  run or a manual retirement in between is a no-op). Correctness rests on the
  conditional update, not on schedule timing: **exactly one retirement,
  exactly one event** per version.
- Each retirement writes an audit row (`expiryRetired`, actor
  `<component>-sweep`, `actorType: system`) and an outbox row reusing the
  delivered `ProductSpecificationStateChangeEvent` /
  `ServiceSpecificationStateChangeEvent` (`lifecycleStatus: retired`).
  Publication failures are absorbed — the hub outbox sweeper republishes.
- **service-catalog reference-guard**: a candidate is **skipped** when an
  **active decomposition rule in the same environment** targets it (a dev
  rule does not guard a `test` spec). Skips are counted `ExpirySweepSkipped`.
- Retirement **never alters content** — no child-row writes, so in-flight
  orders stay on the exact version they started with.
- The sweep Lambda has **no inbound auth** (IAM-only invocation; no JWT
  path, no VP, no idempotency grants). There is deliberately **no on-demand
  sweep endpoint** (ADR-0027 §5); to run one manually, invoke the function
  directly:
  `aws lambda invoke --function-name <stack-output sweep function> --profile aws-toolkit /dev/stdout`.

### Interval tuning

The rate comes from the stack context `expirySweepIntervalMinutes`
(default `15`). To change it, redeploy the stack with the context override:

```bash
AWS_PROFILE=aws-toolkit npx cdk deploy Galaxy-dev-ProductCatalog \
  -c expirySweepIntervalMinutes=30   # and/or Galaxy-dev-ServiceCatalog
```

The sweep is idempotent by construction, so changing the interval (or running
overlapping schedules) can never double-retire or double-publish.

## 3. Troubleshooting

### 403 `Forbidden`

| Message / context | Cause | Fix |
|---|---|---|
| "test and prod accept configuration only through promotion" | A create/patch/link/delete carried a non-`dev` environment context — the `has`-guarded fail-closed forbid (`<Component>DevOnlyAuthoringForbid`) denies any authoring evaluation outside `dev` | Author in `dev` and promote. Do **not** "simplify" the policy to a plain `when` — the `has` guard is what makes a missing context key deny (TM-01) |
| On approve/reject | The caller is not a platform admin (no `approveCatalogPromotion` permit exists — admins ride the `adminFullAccess` blanket) | Have a platform admin approve; the request stays `pendingApproval` |
| "only the requester may cancel" | A different user tried to cancel | Only the requester may cancel their own pending request |

### 409 reasons

| `reason` | When | What to do |
|---|---|---|
| `NotYetEffective` | Activation (or promotion approval) requested before the source's `validFrom`; the message names the date | Wait for `validFrom` (activation) or raise the promotion after it (approval). State/request unchanged, no event |
| `SourceExpired` | Approval of a source whose `validTo` has already passed (message names the date) — prevents promoting a version the next sweep would immediately retire | The request stays `pendingApproval`. Cancel it and author a fresh version with a future `validTo` |
| `SelfApprovalDisallowed` | The approver is the requester (approve or reject) | A different admin decides; the request stays `pendingApproval` |
| `PendingPromotionExists` | A second promotion was raised for a family that already has one open (message names the open request id) | Cancel or decide the open request first |
| `NotPendingApproval` | Approve/reject/cancel on a request that is no longer `pendingApproval` (e.g. already cancelled) | Read the request (`GET /promotionRequest/{id}`) and act on its current state |
| `NotMostRecentPromotion` | Rollback of a promotion that is not the family's most recent in the target environment (message names the newer request id) | Roll back the newer one first — out-of-order rollback changes nothing |
| `AlreadyRolledBack` | Rollback of a request that is already `rolledBack` | Each promotion rolls back once |
| `StateConflict` | Invalid lifecycle transition; effective-date change on an `active` version; promotion create/approval on a non-`active` source; **rollback swap whose applied version is no longer `active`** — e.g. the expiry sweep already retired it because its copied `validTo` passed (TM-03) | Nothing changed in any case. For the TM-03 case the request stays `promoted` and the rollback point stays `retired` — re-author and re-promote instead |

### 503

| `reason` | Cause | What to do |
|---|---|---|
| `PolicyServiceUnavailable` | Verified Permissions outage (fail closed — every mutation denies access, reads keep working), **or** a call site omitted `context.environment` on an authoring evaluation (the wrapper's TM-01 assertion) | Retry after the VP outage clears. A persistent 503 on a specific route is a code defect — the wrapper fails loudly by design; check the call site carries the environment key |
| `ServiceUnavailable` | OCC retries exhausted (DSQL serialization conflicts) or database unavailable | Safe to retry — the request stays `pendingApproval`, the target is unchanged. Persistent conflicts on one family usually mean a racing promotion/rollback; retry after the race settles |
| `CommandInProgress` | A duplicate idempotent command is in flight | Retry with the same `Idempotency-Key` |

## 4. Event recovery

- Every promotion state change and every sweep retirement is written to the
  component outbox **in the same DSQL transaction** as the state change and
  published post-commit — publication is **at-least-once**.
- A publish failure is absorbed (the API response is unaffected; a
  `PublishFailures` metric is recorded) and the **hub outbox sweeper**
  republishes the row via the `GALAXY_OUTBOX_TABLES` registry
  (`product_catalog_outbox`, `service_catalog_outbox`). No manual redrive is
  needed for catalog events.
- **Consumers dedupe on `eventId`** — a republished event is a no-op for a
  well-behaved consumer. `PromotionStateChangeEvent` carries
  `correlationid` and **no `orderid`**; its `subject` is the promotion
  request id and `data.eventId` equals the envelope id.
- Rejected/failed operations publish **nothing** — if an event is missing,
  first check whether the operation actually committed (the audit trail and
  the request's state are the oracle).

## 5. The audit trail (read-only)

`GET /auditRecord` (filters `entityId`, `entityType`, `action`, `actorId`,
`environment`; paging with `X-Total-Count`/`X-Result-Count`; `fields=`
allow-list; newest first) and `GET /auditRecord/{id}`. Reads are auth-only.
**Every write method on an audit path is a `405 MethodNotAllowed`** and no
DML path against the audit tables exists — records are immutable by
construction. Rejected operations write no record. To answer "who changed
what, when, and what was the prior value", filter by `entityId` and read
`oldValues`/`newValues` (field-level `{field: {old, new}}` for updates and
transitions).