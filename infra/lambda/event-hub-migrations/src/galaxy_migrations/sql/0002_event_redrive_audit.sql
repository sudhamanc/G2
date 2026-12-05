-- 0002_event_redrive_audit.sql — append-only redrive audit (design §Data model).
-- One DDL statement per file (DSQL rule 9). The outcome enum is text + CHECK;
-- message_id is the SQS MessageId (the redrive key); event_id is the envelope
-- eventId when the body parses.
CREATE TABLE event_redrive_audit (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  consumer_id    text NOT NULL,
  message_id     text NOT NULL,
  event_id       text,
  operator       text NOT NULL,
  outcome        text NOT NULL CHECK (outcome IN ('redriven', 'failed')),
  correlation_id text,
  created_at     timestamptz NOT NULL DEFAULT now()
);