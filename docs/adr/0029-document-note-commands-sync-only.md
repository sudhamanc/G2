# ADR-0029: Document and note commands are sync-only (deliberate exception to the §8.2 async-entry default)

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** solution-architect (factory: add-project-documents-and-notes, HLD stage)
- **Change:** add-project-documents-and-notes
- **Applies to:** the `document` and `note` command APIs in `project-management`

## Context

AGENTS.md §8.2 defaults every inbound command API to a sync **and** async
entry sharing one idempotent handler, and `add-project-reporting-and-appointments`
(D6) followed it with an SQS command queue for appointments and report
generation.

This change's proposal (accepted scope, board m-1463) explicitly states that
document upload and note creation are **interactive, synchronous operations**
with no async intake requirement in OM-PM-11/12/13, and specifies no
queue-based variant. Document upload is additionally a two-step
client-mediated protocol (presigned intent → direct S3 PUT → confirm,
ADR-0023) in which the "async" leg — the file transfer — already happens
outside any queue, straight from the browser to S3.

## Decision

- Document attachment/versioning and note creation/deletion ship **sync-only**
  (REST under TMF630 conventions). No SQS command queue and no consumer change
  is added for these commands in this change.
- The §8.2 invariants that matter here are kept in full: `Idempotency-Key`
  required on every command, duplicates return the original result, one
  idempotent domain handler per command, TMF `Error` model.
- If a future change needs async intake (e.g. bulk document migration from an
  external system), it adds the queue in front of the **same** domain handlers
  — the sync-only choice does not foreclose the §8.2 default, it defers it to
  the point where an async producer exists.

## Consequences

**Positive:**

- No new queue, DLQ, ESM or consumer Lambda — the component's idle footprint
  and deploy surface stay exactly as delivered (#6/#7), satisfying the
  cost-minimal §7 posture.
- The two-step presigned protocol stays coherent: a queue between intent and
  PUT would be meaningless (the client, not Galaxy, moves the bytes).
- Interactive operations get interactive latency and error semantics — the
  portal shows the 400 reason (size limit, disallowed type) immediately, which
  the spec scenarios require.

**Negative:**

- A deliberate, documented inconsistency with the §8.2 default and with #7's
  D6 pattern: appointments/reports have a command queue, documents/notes do
  not. Accepted and recorded here so reviewers do not "fix" it; the rationale
  (no async producer exists or is specified; the byte path bypasses Galaxy
  anyway) is the differentiator.
- If a bulk-intake requirement ever lands, the queue must be added then —
  additive, no rework of the domain handlers.

## Alternatives considered

- **Add a command queue for parity with §8.2/#7 D6**: rejected — no async
  producer or consumer requirement exists; it would add an idle-billed-shaped
  surface (queue + DLQ + consumer) for traffic that is by definition
  interactive, and the upload flow's async leg is the browser→S3 transfer,
  which a queue cannot model.
- **Async-only**: rejected — the spec scenarios are interactive (immediate
  400 reasons, 201 with the created resource).