-- 0119 — project_flowback_rejection: the rejected-flowback audit table
-- (add-appointment-flowback, design › Data model › 2; D10 — not #18's
-- ``audit_record``, which is undelivered; mirroring is a trivial additive
-- follow-up once #18 lands). ``reason_code`` / ``reason_message`` carry the
-- non-empty TMF-``Error``-shaped outcome (D10's recorded reading of the
-- delta's "4xx" wording: no HTTP responder on an event path; ``code`` +
-- ``reason`` land here and in the structured log). ``customer_project_id``
-- is nullable — an unresolvable project has none (the rejection still records
-- the references that *were* resolvable). Append-only. One DDL statement per
-- file.
CREATE TABLE project_flowback_rejection (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  source_system_id    text NOT NULL,
  source_external_ref text,
  customer_project_id uuid,
  event_id            uuid NOT NULL,
  reason_code         text NOT NULL,
  reason_message      text NOT NULL,
  correlation_id      text NOT NULL,
  error_code          text NOT NULL DEFAULT '400',
  created_at          timestamptz NOT NULL DEFAULT now()
);