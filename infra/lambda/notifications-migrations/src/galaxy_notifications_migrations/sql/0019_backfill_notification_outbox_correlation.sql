-- 0019_backfill_notification_outbox_correlation.sql — the deadline sweep wrote
-- its announcements with an empty correlation id, which the event hub rejects,
-- so outbox recovery retried them every minute. Each unpublished row takes its
-- own event id as its correlation id and is then published. One DML statement.
UPDATE notification_outbox
SET payload = jsonb_set(
  jsonb_set(
    jsonb_set(payload, '{correlationid}', payload->'id'),
    '{data,correlationId}', payload->'id'),
  '{data,event,notification,correlationId}', payload->'id')
WHERE published_at IS NULL
  AND event_type = 'NotificationCreateEvent'
  AND payload->>'correlationid' = '';
