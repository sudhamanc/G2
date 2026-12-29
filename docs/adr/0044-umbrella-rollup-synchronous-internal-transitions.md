# ADR-0044: Umbrella order roll-up is a synchronous internal transition inside product-ordering

- **Status:** Accepted
- **Date:** 2026-12-28
- **Deciders:** solution-architect (factory HLD stage), scope set by product-analyst (proposal `add-project-hierarchy-model`, OM-INT-06)
- **Change:** `add-project-hierarchy-model`

## Context

TMF622 has no native parent/umbrella roll-up mapping; the roll-up mapping is
Galaxy's (proposal, Assumptions). The delivered product-ordering state machine
(`services/product-ordering/src/product_ordering/domain.py`, `ALLOWED_TRANSITIONS`)
does **not** contain `acknowledged → failed` or `inProgress → cancelled`, yet the
change's product-ordering delta MODIFIES the delivered TMF622 state machine
requirement to declare exactly those two transitions as umbrella roll-up
exceptions. The spec requires the roll-up to be re-evaluated on each child order
state change or acceptance and immediately after an umbrella leaves an own-flow
state (`held`/`pending` → `inProgress`), to publish exactly one parent
`ProductOrderStateChangeEvent` per changing roll-up committed with the change,
and to publish nothing for a non-changing roll-up, a redelivered child change or
a rejected command.

Child orders and umbrellas live in the same component (product-ordering owns
TMF622). The delivered apply path (`reports.py`, `cancellation.py`,
`accept.py`) already applies state changes in one DSQL transaction with
transactional-outbox rows (ADR-0032). An order-level durable execution is
banned (AGENTS.md §2.2/§9) and unnecessary: the roll-up is a pure function of
child states.

## Decision

1. **Compute the roll-up synchronously inside product-ordering, in the same DSQL
   transaction as the triggering child state change, acceptance or own-flow
   transition.** After the child transition is applied, the handler loads the
   child's parent (a typed `parent_order_id` column), evaluates the roll-up
   mapping, and — when the mapped state differs from the umbrella's current
   state — applies the transition and writes the parent outbox row in the same
   transaction. OCC conflicts on the hot umbrella row retry with jittered
   backoff (AGENTS.md §8.4).
2. **Carry the two exceptions as internal-only transitions.** Keep
   `ALLOWED_TRANSITIONS` as the command/report transition set (a command-driven
   transition to `failed` from `acknowledged` or to `cancelled` from
   `inProgress` still rejects with 409), and add a roll-up set
   `ALLOWED_TRANSITIONS + {acknowledged: +failed, inProgress: +cancelled}`
   used only by the internal roll-up applier. The TMF622 contract documents the
   two exceptions per the spec delta; the state machine requirement as modified
   is the superset guard.
3. **Roll-up finality and precedence.** `completed`, `failed` and `partial`
   roll-up states are final: child-order intake rejects a child naming such an
   umbrella with a TMF-shaped 409 (local read, no cross-service call). The
   roll-up never overwrites an umbrella's own-flow states (`pending`, `held`,
   cancellation states, `cancelled`, `rejected`), never moves `inProgress` back
   to `acknowledged`, and zero children never map to a completion outcome.
4. **product-ordering stamps the classification.** The order resource and its
   events carry a declared classification (umbrella / child / transactional,
   plus the parent/agreement/project references). service-ordering reads the
   classification (event-as-trigger, ADR-0015) and skips decomposition for
   umbrellas and umbrella revisions; orchestration needs no change because no
   service order exists for an umbrella.

## Consequences

- One transaction gives exactly-one-event semantics for free: the child's own
  event and the parent roll-up event commit together via the outbox; a rejected
  or redelivered transition never reaches the apply step, so nothing is
  published (spec scenarios).
- No new consumer, queue or execution type; idle cost stays at zero.
- Hot umbrellas (many children completing at once) contend on one row; OCC
  retry with jittered backoff bounds it. Showcase volumes (≤ 20 children per
  umbrella) make this a non-issue.
- The state machine contract now declares two internal-only edges; reviewers
  must check that command paths still reject them with 409.
- Residual risk (recorded, human-accepted): a child order naming an umbrella in
  an own-flow final state (`cancelled`/`rejected`) is not explicitly rejected at
  intake; the roll-up simply never runs for it.

## Alternatives

- **Event-driven roll-up consumer** (an internal event re-consumed by
  product-ordering): rejected — adds latency, ordering and duplicate-delivery
  risk for a computation that is a pure function of rows in the same database,
  and would need its own idempotency guard for the "redelivered child change
  publishes nothing" rule.
- **Scheduled sweeper re-evaluating roll-ups**: rejected — stale parent states
  between sweeps violate the "exactly one event per change, committed with the
  change" requirement.
- **Order-level durable execution**: banned (AGENTS.md §2.2) and unnecessary.