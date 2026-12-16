-- 0120 — the unique event_id index on project_flowback_rejection
-- (add-appointment-flowback, design › Data model › 2; D10) — the second
-- dedupe layer: the consumer's claimed-event guard makes a reprocessed event
-- effect-free; if a redrive ever slips past the claim TTL (7 days), the
-- unique key refuses a second rejection row for the same event (the insert's
-- unique violation is caught and treated as the duplicate ack). One DDL
-- statement per file.
CREATE UNIQUE INDEX ASYNC project_flowback_rejection_event_uq
  ON project_flowback_rejection (event_id);