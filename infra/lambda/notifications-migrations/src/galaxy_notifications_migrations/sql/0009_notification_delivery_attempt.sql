-- 0009_notification_delivery_attempt.sql — per-send attempt history.
-- Resend rows REQUIRE the acting operator (audit, TM-4 family): the DB CHECK
-- enforces it so a code path can never record an unattributed resend.
CREATE TABLE notification_delivery_attempt (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  delivery_id       uuid NOT NULL REFERENCES notification (id),
  attempt_no        integer NOT NULL,
  kind              text NOT NULL,
  status            text NOT NULL,
  error_reason      text,
  operator_user_id  text,
  created_at        timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_attempt_kind CHECK (kind IN ('auto','resend')),
  CONSTRAINT ck_attempt_status CHECK (status IN ('sent','failed')),
  CONSTRAINT ck_attempt_resend_operator CHECK (
    (kind = 'resend' AND operator_user_id IS NOT NULL) OR kind = 'auto')
);