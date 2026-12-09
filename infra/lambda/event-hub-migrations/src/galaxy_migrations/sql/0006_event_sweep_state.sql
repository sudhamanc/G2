-- 0006_event_sweep_state.sql — hub-owned outbox sweep state (design › Outbox
-- sweeper; threat-model TM-06). One DDL statement per file (DSQL rule 9);
-- the async index on (outbox_table, quarantined) is 0007. outbox_table values
-- are CDK-maintained and regex-validated (D9), never user input; last_error
-- is truncated and never carries the payload or a secret.
CREATE TABLE event_sweep_state (
  outbox_table    text NOT NULL,
  row_id          uuid NOT NULL,
  attempts        int NOT NULL DEFAULT 0,
  first_failed_at timestamptz,
  last_failed_at  timestamptz,
  quarantined     boolean NOT NULL DEFAULT false,
  last_error      text,
  PRIMARY KEY (outbox_table, row_id)
);