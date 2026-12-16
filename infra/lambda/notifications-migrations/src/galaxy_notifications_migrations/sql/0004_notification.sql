-- 0004_notification.sql — one row per (recipient, source, channel); the read
-- model (design › Data model). Every filtered/sorted field is a typed column;
-- the email delivery outcome rides inline (delivery_state, delivery_last_error,
-- delivery_updated_at) mirroring the sibling email-channel row.
-- recipient_email: the delivery record keeps the recipient's email address at
-- resolution time for operations diagnosis (design › Integration — "the
-- delivery record keeps recipient_email for operations diagnosis"; the
-- contract's NotificationDelivery.recipientEmail). Set on email-channel rows
-- only; never logged; never announced (the asyncapi AnnouncedNotification has
-- no email field — structural).
CREATE TABLE notification (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  recipient_user_id  text NOT NULL,
  channel            text NOT NULL,
  category           text NOT NULL,
  severity           text NOT NULL,
  title              text NOT NULL,
  body               text NOT NULL,
  rule_id            uuid NOT NULL,
  rule_name          text,
  order_id           text,
  project_id         text,
  task_id            text,
  task_title         text,
  task_due_date      date,
  source_event_id    text NOT NULL,
  correlation_id     text NOT NULL,
  recipient_email    text,
  state              text NOT NULL DEFAULT 'unread',
  delivery_state     text,
  delivery_last_error text,
  delivery_updated_at timestamptz,
  created_at         timestamptz NOT NULL DEFAULT now(),
  read_at            timestamptz,
  updated_at         timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_notification_channel CHECK (channel IN ('in-app','email')),
  CONSTRAINT ck_notification_category CHECK (category IN
    ('jeopardy','milestone-reached','po-sent','task-due','overdue','at-risk')),
  CONSTRAINT ck_notification_severity CHECK (severity IN ('info','warning','critical')),
  CONSTRAINT ck_notification_state CHECK (state IN ('unread','read')),
  CONSTRAINT ck_notification_delivery_state CHECK (delivery_state IS NULL OR
    delivery_state IN ('pending','sent','failed')),
  CONSTRAINT ck_notification_source_event_len CHECK (char_length(source_event_id) <= 512)
);