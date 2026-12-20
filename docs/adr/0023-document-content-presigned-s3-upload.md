# ADR-0023: Document content is stored via presigned direct-to-S3 upload with a server-enforced policy

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** solution-architect (factory: add-project-documents-and-notes, HLD stage)
- **Change:** add-project-documents-and-notes
- **Applies to:** the `document` resource in `project-management` and the Project Portal documents area

## Context

The spec requires versioned documents with file content, retrievable as a
download, with upload-time enforcement of a MIME-type allow-list and a maximum
file size (default 25 MB) that operations can change **without a deployment**,
and that rejected uploads store nothing.

Constraints: Lambda-only compute; the API is an API Gateway **HTTP API** in
front of Lambda, whose synchronous payload ceiling (~10 MB at the gateway,
6 MB for the Lambda event) is **below the 25 MB default**; the shared
documents S3 bucket already exists (AGENTS.md §5) with an established
presigned-GET download precedent (ADR-0019); no VPC, no hourly-charged
service (§7); configuration lives in environment variables and SSM (§8.5);
rejected operations must publish no events and store nothing.

## Decision

- **Uploads go directly from the browser to S3 via a presigned PUT**, in two
  server-mediated steps:
  1. **Intent** (`POST`, JSON, `Idempotency-Key`): the caller submits document
     metadata (name, type, scope, declared MIME type, declared size). The
     server enforces the file-type/size policy **here first** (rejecting with a
     400 TMF `Error` before touching S3), runs the Cedar decision, then returns
     a presigned PUT URL for a server-generated **staging key**
     (`project-documents-staging/{projectId}/{uploadId}`) carrying S3 conditions
     that pin the exact `Content-Type` and bound `Content-Length`
     (`content-length-range`: 0..max) so S3 itself rejects any upload that
     deviates from what was approved.
  2. **Confirm** (`POST /document`, JSON, `Idempotency-Key`): the caller
     submits the `uploadId`. The server performs an S3 `HEAD` (the object
     exists, actual size ≤ max, stored MIME type on the allow-list), then in
     **one DSQL transaction** copies the object to the immutable final key
     (`project-documents/{projectId}/{documentId}/v{n}`), writes the document /
     version rows and the outbox event row, and best-effort deletes the staging
     object. A 1-day S3 lifecycle expiry on the staging prefix is the backstop
     for confirms that never arrive (garbage costs pennies, never leaks).
- **Downloads are presigned GETs valid 15 minutes**, generated only after the
  Cedar decision, with `response-content-disposition` carrying the stored file
  name and `response-content-type` the stored MIME type (ADR-0019 precedent).
  No document byte ever transits Lambda.
- **The upload policy is deploy-free configuration**: one SSM parameter
  (`/galaxy/<env>/project-management/document-policy`, JSON: MIME allow-list,
  max bytes, custom document types), read per intent with a short in-memory TTL
  (≤ 30 s). Changing it takes effect within the TTL, with no deploy.

## Consequences

**Positive:**

- 25 MB (and larger, if operations raise the config) uploads work at all —
  Lambda passthrough physically cannot carry them.
- The file bytes never touch Lambda: no 10 MB gateway ceiling, no memory or
  duration cost proportional to file size, no double bandwidth charge, no
  cold-start latency on uploads. S3 storage and per-request pricing only;
  **no hourly-charged service is added** (§7 satisfied).
- Enforcement is layered and cheap: policy check + Cedar at intent (400/403
  before storage), S3 conditions at PUT, HEAD re-check at confirm. A rejected
  upload stores nothing in the database and publishes no event, per spec.
- Final keys are immutable per (document, version), matching the bucket's
  versioning-OFF posture; "previous versions remain retrievable" holds by
  construction.

**Negative:**

- Upload is a two-step client protocol instead of one call. Accepted: the
  portal owns the UX (a single "upload" action internally performs intent →
  PUT → confirm), and the API stays honest for programmatic callers.
- Unconfirmed staging objects can exist for up to a day. Accepted: bounded,
  lifecycle-managed, invisible to every API.
- A presigned PUT is a short-lived bearer credential scoped to one exact key,
  one content type and a size bound — the exposure window is minutes and the
  blast radius is one unpublished staging object (mitigation noted; same class
  as ADR-0019's presigned GETs).
- A policy tightening (e.g. removing a MIME type after an incident) is not
  guaranteed to take effect within the advertised ≤30 s TTL while SSM is
  unavailable: warm environments serve the last-known-good policy of any age,
  so an SSM outage can delay a restriction rollout beyond the TTL (threat
  model TM-3). A loosening is never delayed, and a stale restriction is still
  a restriction — the caveat is one-directional.

## Alternatives considered

- **Lambda passthrough (client → API → S3 `PutObject`)**: rejected — the 25 MB
  default exceeds the API Gateway HTTP API payload limit, so the spec's own
  default would be unreachable; raising per-route limits does not remove the
  6 MB Lambda event ceiling. Would also charge bytes twice (ingress + Lambda →
  S3) and burn memory/duration proportional to file size.
- **Multipart upload with presigned part URLs**: rejected as unnecessary
  complexity at a 25 MB scale; can be layered under this decision later
  unchanged if the configured maximum grows past what a single PUT handles.
- **Policy in a DSQL config table**: rejected — it is operational configuration,
  not domain data; §8.5 puts configuration in env/SSM, and a table would add a
  read path and cache-invalidation question for no benefit.
- **Virus scanning / DLP on confirm**: out of scope per the proposal; the
  design keeps a single confirm choke point where such a check could be added
  without a contract change.