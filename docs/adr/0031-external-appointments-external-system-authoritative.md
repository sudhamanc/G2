# ADR-0031: Externally sourced appointments are external-system-authoritative

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** solution-architect (factory: add-appointment-flowback)
- **Change:** `add-appointment-flowback` (OM-PM-51, roadmap row 20)

## Context

The delivered appointment domain (`2026-12-11-add-project-reporting-and-
appointments`) defines one lifecycle for every appointment: reschedule only
while `initialized` (ADR-0018), forward-only TMF646 states, terminal states
refuse any patch, and native-side `PATCH`/cancel are the only mutation
paths. `add-appointment-flowback` introduces records whose mutations arrive
as hub events from an external fulfillment tool that owns its own calendar.

Two semantics questions arise, and the proposal explicitly delegates both to
design (Out of scope: "whether the native API accepts or refuses mutations of
them is a design decision"):

1. **Flowback transition policy.** The spec's reschedule scenario applies a
   new time window to a record in state `confirmed` — which the native rule
   (ADR-0018) would refuse with 409. The external system must be able to
   reschedule what it booked, or the flowback would be stuck at booking time.
   The spec also requires that notifications carrying a state transition the
   record does not allow change nothing and be recorded as a rejected
   flowback with a reason.
2. **Native-side mutation of external records.** If the delivered PATCH/cancel
   paths keep mutating external records, two writers own one record with
   divergent truth: a PM edits the window natively while the external tool
   reports a different one, and the "single view" is single in name only.

Constraints: the parallel wave forbids modifying any delivered requirement,
so native-record behavior must stay bit-for-bit; the spec scenarios (not
covering terminal-state reschedules or native edits of external records) bound
what is observable; DSQL keeps one `project_appointment` table for both
sources.

## Decision

**An appointment record carries a source attribution (`source` native |
external, plus `source_system_id` and `source_external_ref`), and the two
sources follow different mutation policies on the same table:**

1. **One record per external appointment**, matched inside the ingestion
   transaction by `(source_system_id, source_external_ref)` — a
   re-sent or redelivered create with a fresh notification id updates the
   same record instead of duplicating it. A `CREATE UNIQUE INDEX ASYNC` on
   the pair is a backstop, not the primary mechanism (async index build lag).
2. **Flowback policy for external records:** forward-only TMF646 state
   machine (`initialized → confirmed → completed | failed`;
   `initialized | confirmed → cancelled`); **reschedules (time window,
   place, participants) are applied while `initialized` or `confirmed`** —
   the external system owns its calendar, which is exactly what the spec's
   `confirmed`-state reschedule scenario requires. A reschedule notification
   for a **terminal** record is refused as a rejected flowback with a reason
   (the bounded reading of the spec's "across the TMF646 states": no scenario
   covers terminal reschedules, and refusing matches the native
   terminal-state behavior and prevents resurrecting finished visits).
   Backward state transitions (e.g. `completed → confirmed`) change nothing
   and are recorded as rejected flowbacks, per the spec.
3. **Native-side mutation of external records is refused:** `PATCH`/cancel of
   an external record answers 409 (`StateConflict`, reason naming the
   external ownership), commits nothing, publishes no event, and is logged.
   The external system is authoritative for its own appointments. No
   delivered scenario is violated — none involves an external record — and
   the delivered lifecycle rules for native records are unchanged.
4. **Rejections are audited** in a new PM-owned `project_flowback_rejection`
   table (source system, external ref, nullable appointment id, event id,
   TMF-`Error`-shaped non-empty code + reason, correlation id) — not in
   change #18's `audit_record`, which is concurrent and undelivered;
   mirroring rejections into `audit_record` after #18 lands is a trivial
   additive follow-up.

## Consequences

- **Positive:** single source of truth per record — the external system
  mutates its own appointments, Galaxy mutates its own — so the "single PM
  view" is single in fact, not just in presentation. The native 409 guard is
  a few lines in the delivered handlers and cannot desync anything.
- **Positive:** the flowback policy is a pure function over the `source`
  column, unit-testable against every spec scenario without standing up a
  simulator; ADR-0018's native machine is untouched for native records.
- **Negative:** one table now carries two transition policies; readers of the
  code must know which policy applies (the `source` column makes this
  explicit, and both policies share the TMF646 state vocabulary).
- **Negative:** the native-mutation refusal (decision 3) is not yet an
  ADDED requirement in any delta — a traceability gap flagged to the
  product-analyst on the board (non-blocking; the behavior is decided either
  way, and the test plan covers it).
- **Negative:** an external appointment cannot be cancelled from Galaxy even
  by an admin — the operator must act in the external tool (or via a future
  outbound-booking change, explicitly out of scope). Accepted: that is the
  authoritative-system model the requirement implies.
- **Risk:** a misconfigured mapping could mark a native booking as external
  (or vice versa) and switch its policy. Mitigation: the source columns are
  written only by their own path (native create vs flowback ingestion), are
  readOnly in the API contract, and are not patchable.

## Alternatives considered

1. **Apply the native lifecycle to external records too** (reschedule only
   while `initialized`). Rejected: it contradicts the spec's reschedule
   scenario (a `confirmed` record must accept a new time window) and would
   make the external tool's own reschedules unrepresentable.
2. **Accept native edits of external records** (delivered rules apply
   source-agnostically). Rejected: two writers on one record with no
   arbitration — the split-brain the requirement exists to prevent; the
   proposal's own wording ("the external system is authoritative for its own
   appointments") points the other way.
3. **A separate table (or component) for external appointments.** Rejected:
   the requirement is a *single* appointment view with the same scoping,
   paging and headers; a second store would duplicate the read model, the
   Cedar scoping and the list API for no benefit, and merging two tables at
   read time is strictly worse than one.
4. **Record rejections in change #18's `audit_record` trail.** Rejected for
   this change: #18 (`add-entity-audit-trail`) runs concurrently and is not
   delivered — depending on an undelivered table would violate the
   additive-only parallel-wave constraint. The standalone table keeps this
   change self-contained; the follow-up mirroring is noted.
5. **Let terminal records absorb late notifications silently** (drop on
   floor). Rejected: the spec requires rejected flowbacks to be recorded
   with a reason; silent drops would make missed or mis-sequenced
   notifications invisible to operations.