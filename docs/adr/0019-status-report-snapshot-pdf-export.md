# ADR-0019: Status reports are immutable snapshot instances exported as S3-hosted PDFs

- **Status:** Accepted
- **Date:** 2026-12-09
- **Deciders:** solution-architect (factory: add-project-reporting-and-appointments, HLD stage)
- **Change:** add-project-reporting-and-appointments
- **Applies to:** the `statusReport` resource in `project-management`

## Context

The spec requires: on-demand report generation from live data (project health,
per-site progress, milestones, the jeopardy roll-up, open RAID items, upcoming
appointments); each generation **recorded** as a report instance with a
generation timestamp; regenerating produces a **new** instance and an old
instance is never mutated; and the report is **exportable as a downloadable
document**. The proposal explicitly leaves the export format open ("a design
decision; the spec only requires that an export is offered and is a document
download").

Constraints: Lambda-only compute (no headless browser, no container image
service), no new hourly-charged service, the shared documents S3 bucket
already exists (AGENTS.md §5), and the report must be a stable artifact a PM
can share after the fact.

## Decision

- **Generation is a snapshot.** `POST /statusReport` reads the live
  projections in one DSQL transaction and inserts a `project_status_report`
  row: an immutable `snapshot` jsonb (the full report body) plus
  `generated_at`. The instance is never updated afterwards; regenerating
  inserts a new row.
- **Export is a PDF artifact in S3.** `POST /statusReport/{id}/export` renders
  the stored snapshot to a PDF with a **pure-Python** renderer (no native
  dependencies, no Lambda layer, no headless browser), stores it under the
  server-generated key `project-reports/{projectId}/{reportId}.pdf` in the
  shared documents bucket, records the key on the instance row, and returns a
  **presigned GET URL valid for 15 minutes** (single object, generated only
  after the Cedar decision, never logged).
- The render happens at export time from the stored snapshot, so the artifact
  always matches the recorded instance byte-for-byte in content.

## Consequences

**Positive:**

- Instances are immutable and auditable — the spec's "instance generated at t1
  is unchanged" holds by construction (no UPDATE path exists).
- The download hot path is S3, not Lambda: no document streaming through the
  API, presigned URL, near-zero cost.
- Pure-Python rendering keeps the Lambda bundle small and the deploy simple;
  no system libraries to vendor.
- The snapshot jsonb is never filtered on, so it is DSQL-legal (`jsonb` is not
  indexable) and the instance list stays a typed-column query.

**Negative:**

- PDF is not editable by the PM; layout changes require a code change.
  Accepted for a showcase: the artifact is a stakeholder document, and the
  JSON instance remains available via the API for programmatic use.
- Presigned URLs are bearer credentials for one object; a leaked URL is usable
  for up to 15 minutes. Mitigated by the short TTL and single-object scope.

## Alternatives considered

- **Render on demand at export time from live data.** Rejected: it would make
  the exported document diverge from the recorded instance (the spec requires
  the instance to be unchanged and retrievable), and "live" data may have moved
  on since generation.
- **HTML document download.** Viable fallback (kept in the design's Risks if
  the PDF renderer proves problematic) but rejected as primary: a PDF is the
  conventional "status report document" for the stakeholder story and prints
  cleanly.
- **WeasyPrint / headless Chromium HTML→PDF.** Rejected: native dependencies
  or system libraries that do not bundle cleanly on Lambda; heavy bundle for a
  showcase-scale document.
- **A durable execution per report generation.** Rejected (design D9):
  generation is seconds-long, read-mostly and idempotent; a plain synchronous
  Lambda operation with the async command queue as escape hatch is simpler.
