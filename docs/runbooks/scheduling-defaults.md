# Runbook: scheduling defaults (lead time and at-risk window)

Operates the platform scheduling-defaults parameter delivered by
`add-four-date-model` (ADR-0039):

- **Parameter:** `/galaxy/dev/platform/scheduling-defaults` (pattern
  `/galaxy/<env>/platform/scheduling-defaults`), SSM Parameter Store,
  `String`, tier `Standard`.
- **Seeded:** create-once by the `SchedulingDefaultsSeed` custom resource in
  `Galaxy-dev-Orchestration`.
- **Read by:** the orchestration API/router Lambda (sync plan build, plan/job
  reads and hold/unhold/fallout/cancellation commands), the orchestration
  coordinator and sweeper, and the project-management API function, consumer
  and evaluator — both owning components read the same parameter so they can
  never disagree about the same order's status.
- **Changed by:** an operator with IAM write rights on the parameter, with no
  deployment, no code release and no ticket.

A change affects only the two derived-date rules below; no contract, schema or
domain data changes.

## 0. Prerequisites

- `Galaxy-dev-Orchestration` (which seeds the parameter create-once) and the
  reading components are deployed — see `docs/runbooks/deploy-dev.md` and the
  change's deploy order (identity-access → product-ordering → orchestration →
  project-management; release is an operator gate).
- Before the orchestration stack is deployed, or if the parameter is missing,
  `get-parameter` returns `ParameterNotFound` and readers fall back to
  `(14, 0)` (§5).
- AWS CLI profile `aws-toolkit`, region `us-east-2` (AGENTS.md §7).

## 1. What the parameter controls

| Field | Meaning | Shipped value | Bounds |
|---|---|---|---|
| `defaultLeadTimeDays` | Platform default lead time (days). The SLA basis falls back to `acceptance date + lead time` when no committed date is set; it is also the lead time base in the forecast computation. | `14` | integer `1..365` |
| `atRiskWindowDays` | At-risk window (days). `0` = disabled (strict `forecast > SLA basis`, the default). `N > 0` also marks an item At-Risk when its forecast lies within `N` days before the SLA basis (`forecast > basis − N days`). | `0` | integer `0..365` |

The parameter document, as seeded, is:

```json
{"defaultLeadTimeDays": 14, "atRiskWindowDays": 0}
```

Both keys are required, unknown keys are rejected, and both values must be
JSON integers (booleans, strings and floats are rejected). The parameter is
**configuration, not a secret** — never write credentials or PII into it.

Rules the values drive (shared pure module `galaxy_common.scheduling`,
ADR-0040):

- **SLA basis** = committed date (`expectedCompletionDate`) when set, else
  acceptance date + resolved lead time (source `leadTimeFallback`). The
  acceptance anchor is the UTC calendar date of the order's `creationDate` at
  `00:00:00Z`.
- **At-Risk** = not complete, not in a final state, not Overdue, and
  `forecast > basis` (window `0`) or `forecast > basis − window` (window `> 0`).
  Comparisons are strict; Overdue is never At-Risk.

## 2. Read the current value

```bash
aws ssm get-parameter \
  --name /galaxy/dev/platform/scheduling-defaults \
  --profile aws-toolkit --region us-east-2
```

The value is in `.Parameter.Value` as the JSON document above. The parameter
description in the console states the bounds (`defaultLeadTimeDays 1..365`,
`atRiskWindowDays 0..365`).

## 3. Change a value (no deploy)

Set **both** keys in every write — the document is replaced as a whole.
`--overwrite` updates an existing parameter; omit it and AWS errors if the
parameter already exists. Keep `--type String`.

```bash
aws ssm put-parameter --name /galaxy/dev/platform/scheduling-defaults --type String --overwrite --value '{"defaultLeadTimeDays":21,"atRiskWindowDays":10}' --profile aws-toolkit --region us-east-2
```

Reset to the shipped defaults:

```bash
aws ssm put-parameter --name /galaxy/dev/platform/scheduling-defaults --type String --overwrite --value '{"defaultLeadTimeDays":14,"atRiskWindowDays":0}' --profile aws-toolkit --region us-east-2
```

The write succeeds only when the document passes the closed validation model
(bounds, integers, no unknown keys). A document that fails validation is
*stored* by SSM but is rejected on read — the reader then falls back (§5).

**Do not** replace the parameter with a CDK-managed `AWS::SSM::Parameter`. The
seed custom resource is deliberately create-only (put **without** `Overwrite`
at stack creation, no-op on `Update`), so an operator's in-place edit survives
every future stack redeploy and CFN drift correction never reverts it. The
parameter is created only at stack creation; if it is deleted, a redeploy does
not re-seed it — re-create it with the command above.

```mermaid
flowchart LR
    OP["operator<br/>aws ssm put-parameter"] --> P["SSM parameter<br/>/galaxy/dev/platform/scheduling-defaults"]
    SEED["SchedulingDefaultsSeed CR<br/>(create-only seed)"] -.->|"PutParameter without Overwrite"| P
    P --> R1["orchestration API (router)<br/>coordinator + sweeper"]
    P --> R2["project-management API<br/>consumer + evaluator"]
    R1 --> C["cached reader (TTL ≤ 30 s)<br/>closed validation"]
    R2 --> C
    C --> W["at-risk window: read live<br/>at every evaluation and read"]
    C --> L["lead time: snapshotted at<br/>plan build / project ensure"]
```

## 4. Effect timing

The shared reader caches the value in memory per execution environment for
`SCHEDULING_DEFAULTS_TTL_SECONDS` (set to `30`; any configured value is capped
at 30 s).

| Changed field | When it takes effect |
|---|---|
| `atRiskWindowDays` | **Read live** at every evaluation and every read. A warm environment sees the new value once its cache expires (≤ 30 s), and the transition is applied on the **next evaluation**: orchestration sweeper and project-management evaluator both run on EventBridge Scheduler `rate(5 minutes)`, so the persisted derived status, the milestone `derivedStatus` filter and the transition announcement trail by at most one 5-minute interval after that. Single-resource API reads recompute the derived status at request time with the live window and write nothing. |
| `defaultLeadTimeDays` | **Snapshotted**: resolved once when a plan is built (`orchestration_plan.lead_time_days`) and when a project order is ensured (`project_order.lead_time_days`). Changes affect only plans and orders built **afterwards**; in-flight plans/orders keep the lead time resolved when they started. |

Notes for operators:

- **Legacy rows with no snapshot** (created before the four-date model) take
  the **current** default lead time on their first lazy backfill — the
  orchestration sweeper's reconciliation pass for plans, and the
  project-management evaluator/consumer for project orders. A lead-time change
  made before such a row is backfilled therefore applies to it.
- **A widened window causes a burst of transition events** on the next
  evaluation — one `PlanItemAtRiskRaisedEvent` / `PlanItemAtRiskClearedEvent` /
  site or milestone event per affected item (bounded by the owning order's
  items), exactly once per transition. Resetting the window to `0` clears the
  window-driven At-Risk items the same way. This is accepted behaviour, not a
  defect.
- Widening the window never makes a completed, final, cancelled or Overdue
  item At-Risk.

## 5. Fallback behaviour (invalid, missing or unreadable value)

On a read or parse failure the reader never raises and never blocks
evaluation:

1. **Last-known-good** — if this execution environment has ever cached a valid
   value, that value is served until the SSM read succeeds again.
2. **Shipped defaults `(14, 0)`** — on a cold environment with no cached value
   (or with a parameter that has never been valid), the reader serves the
   shipped defaults: `defaultLeadTimeDays` `14`, `atRiskWindowDays` `0`
   (strict `forecast > basis`).

In both cases it logs a warning (`scheduling-defaults fallback in use`, with
`parameter`, `failure` and `source` = `last-known-good` or `shipped-defaults`)
and increments the **`SchedulingConfigFallbacks`** count metric in the
`Galaxy` namespace. The fallback outcome is cached for the TTL too (at most
one SSM attempt per interval during an outage).

The triggers are: parameter missing (not created / deleted), empty value,
invalid JSON, a missing key, an unknown key, a non-integer or boolean value,
or an out-of-range value; also any SSM error (`AccessDenied`, throttling,
outage).

The last-known-good cache carries the ADR-0023 one-directional caveat: during
an SSM outage (or while an invalid document is stored) a warm environment
keeps serving the last successfully read value until the cache refreshes and
SSM returns a valid document, so a chosen restriction can be delayed beyond
the TTL. The shipped defaults `(14, 0)` apply only where no valid value has
ever been cached.

Check for fallbacks:

```bash
aws cloudwatch get-metric-statistics \
  --namespace Galaxy --metric-name SchedulingConfigFallbacks \
  --start-time <ISO-8601 UTC> --end-time <ISO-8601 UTC> \
  --period 300 --statistics Sum \
  --profile aws-toolkit --region us-east-2
```

A non-zero value means an evaluation or read ran on the fallback value; fix
the parameter (or the SSM access) and confirm the next refresh is clean.

## 6. Write-side accountability (advisory A-2)

Write-side accountability for the parameter relies on **AWS IAM and
CloudTrail** for `ssm:PutParameter` — there is **no application audit record**
for a parameter change.

- **Who can read:** the project execution roles hold read-only
  `ssm:GetParameter` on the exact parameter ARN
  (`arn:aws:ssm:us-east-2:<account-id>:parameter/galaxy/dev/platform/scheduling-defaults`,
  no wildcard): the orchestration API/router Lambda, the orchestration
  coordinator and sweeper, and the project-management API function, consumer
  and evaluator. The seed
  custom-resource role also holds `ssm:GetParameter` for its create-time
  existence check. No other grant in the project's stacks references this
  parameter.
- **Who can write:** within the project's stacks, **only the seed
  custom-resource role** (`SchedulingDefaultsSeedFunction` of the
  `SchedulingDefaultsSeed` custom resource in `Galaxy-dev-Orchestration`)
  holds `ssm:PutParameter` on the parameter ARN — used only for the
  create-once seed, and paired with `ssm:GetParameter` (existence check) and
  `ssm:DeleteParameter` (stack teardown) on the same exact ARN. **No project
  execution role holds `ssm:PutParameter`** (or any write verb) on the
  parameter. Human operators change the value with their own AWS identity,
  which must carry IAM permission for `ssm:PutParameter` on that ARN.
- **Audit trail:** every write (operator or seed) is recorded by CloudTrail as
  an `ssm.amazonaws.com` `PutParameter` management event carrying the caller
  identity, the time and the request parameters (parameter name and value).
  Query it:

```bash
aws cloudtrail lookup-events \
  --lookup-attributes AttributeKey=EventName,AttributeValue=PutParameter \
  --start-time 2026-12-01T00:00:00Z \
  --profile aws-toolkit --region us-east-2 \
  --output json
```

  The returned event's `CloudTrailEvent` JSON names the parameter in
  `requestParameters.name`; filter to
  `/galaxy/dev/platform/scheduling-defaults`. CloudTrail LookupEvents covers
  the last 90 days.

If a parameter change cannot be explained by an operator action, investigate
IAM principals and credentials in the account; the project's execution roles
cannot write the parameter.

## 7. Troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| Derived statuses still show the old At-Risk window | Cache TTL (≤ 30 s) plus the 5-minute sweep cadence has not elapsed | Wait up to one sweep interval; a single-resource read is exact once the environment's cache expires |
| A newly built plan ignored a lead-time change | Plan built before the change, or resolved before the cache expired (≤ 30 s) | The snapshot is intentional (ADR-0039): rebuild the plan / create the order after the cache refreshes |
| `SchedulingConfigFallbacks` above zero | Parameter missing, invalid JSON, out-of-bounds, unknown key, non-integer or boolean value, or SSM access error | `aws ssm get-parameter` (§2) and fix the document (§3); check the role still has `ssm:GetParameter` on the exact ARN; inspect the warning log `scheduling-defaults fallback in use` with `failure` and `source` |
| Operator `put-parameter` fails with `ParameterAlreadyExists` | `--overwrite` omitted on an existing parameter | Add `--overwrite` |
| Parameter absent after a redeploy | The seed CR only creates at stack creation (seed-once); `Update` is a no-op | Re-create it with the command in §3; readers fall back to `(14, 0)` meanwhile |
| Unexpected At-Risk transition burst after a change | Window widened (`N > 0`) — one event per affected item/site/milestone | Expected; bounded by the order's items; reset the window to `0` if not intended |
| An in-flight plan's fallback basis date moved after a lead-time change | Only possible for a legacy row whose `lead_time_days` snapshot was still NULL and got backfilled with the current default | Expected for pre-change rows (§4); plans with a snapshot are never rewritten |
| `AccessDenied` calling SSM from a function | Execution role lost its exact-ARN `ssm:GetParameter` grant, or the parameter ARN does not match the env's parameter name | Confirm the env var `SCHEDULING_DEFAULTS_PARAMETER` and the stack's grant reference the same ARN |

## 8. Verify after a change

1. `aws ssm get-parameter` (§2) returns the JSON you wrote.
2. No deployment ran and the parameter description is unchanged.
3. After up to one sweep interval (5 minutes) plus the ≤ 30 s cache TTL,
   read a milestone (`GET /milestone/{id}`) or an orchestration job
   (`GET /processFlow/{id}/job`) and confirm the derived status reflects the
   new window; the milestone list `derivedStatus` filter reflects it after the
   same interval. Single-resource reads reflect it as soon as the
   environment's cache expires.
4. Confirm `SchedulingConfigFallbacks` is not increasing (§5).

## Links

- Change: `openspec/changes/archive/2026-12-28-add-four-date-model/` — `design.md` › Configuration
  (parameter JSON, bounds, read TTL, seed CR, operator command), › Security
  and IAM (exact-ARN grants), › Workflows (SLA basis, At-Risk, sweeper and
  evaluator); `factory/threat-model.md` advisory **A-2** and threat **T-4**
- ADRs:
  [`docs/adr/0039-shared-scheduling-defaults-ssm-parameter.md`](../adr/0039-shared-scheduling-defaults-ssm-parameter.md)
  (scheduling defaults), [`docs/adr/0040-shared-four-date-derivation-rules.md`](../adr/0040-shared-four-date-derivation-rules.md)
  (shared derivation module), [`docs/adr/0042-per-component-scheduled-derived-date-evaluation.md`](../adr/0042-per-component-scheduled-derived-date-evaluation.md)
  (5-minute evaluation schedules), [`docs/adr/0023-document-content-presigned-s3-upload.md`](../adr/0023-document-content-presigned-s3-upload.md)
  (the create-once SSM parameter runtime-configuration precedent)
- Shared reader: `packages/py-common/src/galaxy_common/scheduling_config.py`
  (`SchedulingDefaults`, `SchedulingDefaultsReader`, `parse_scheduling_defaults`,
  `resolve_scheduling_defaults`, `get_scheduling_defaults`)
- Shared derivation: `packages/py-common/src/galaxy_common/scheduling.py`
- Seed custom resource:
  `infra/lambda/orchestration-scheduling-defaults-seed/src/galaxy_orchestration_scheduling_defaults_seed/handler.py`;
  wiring and IAM grants in `infra/lib/orchestration-stack.ts` and
  `infra/lib/project-management-stack.ts`
- Contracts: `contracts/openapi/orchestration.yaml` (job/process-flow read
  fields), `contracts/openapi/project-management.yaml` (milestone/site dates,
  derived status, `derivedStatus` filter)
- Component READMEs: `services/orchestration/README.md`,
  `services/project-management/README.md`, `packages/py-common/README.md`
- Deploy/teardown: `docs/runbooks/deploy-dev.md`
