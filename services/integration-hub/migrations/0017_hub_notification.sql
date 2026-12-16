-- 0017 — hub_notification: the audit + dedupe table (add-appointment-flowback,
-- design › Data model › 1; D4). Append-only: every received notification is
-- recorded with its outcome (accepted, rejected_mapping). The dedupe triple
-- (system_id, external_ref, notification_id) is the unique key added in 0018;
-- external_ref / notification_id are nullable ONLY for outcome=rejected_mapping
-- rows (a mapping failure may occur before either is extracted — payload_hash
-- still identifies the delivery); accepted rows always carry all three non-null
-- (the closed Pydantic model guarantees it). event_id = the hub_outbox row id
-- (== envelope eventId) — the audit→event link the dedupe-hit branch follows.
-- payload_hash = SHA-256 hex of the raw body (never the body — the delivered
-- hub logging pattern). One DDL statement per file.
CREATE TABLE hub_notification (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  system_id       text NOT NULL,
  external_ref    text,
  notification_id text,
  outcome         text NOT NULL
    CHECK (outcome IN ('accepted', 'rejected_mapping')),
  event_type      text
    CHECK (event_type IN ('AppointmentCreateEvent', 'AppointmentStateChangeEvent')),
  event_id        uuid,
  payload_hash    text NOT NULL,
  correlation_id  text NOT NULL,
  received_at     timestamptz NOT NULL DEFAULT now()
);