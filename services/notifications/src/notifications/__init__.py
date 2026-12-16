"""Galaxy notifications component (add-notification-service — ADR-0026).

A pure hub-event consumer + scheduled deadline sweep that turns catalog
rules (data, not code) into per-recipient in-app and email notifications
for internal users. No durable executions: processing is short and
stateless; reliability comes from SQS redelivery, the two-layer dedup
(DynamoDB post-commit marker + the DSQL unique key
``(source_event_id, recipient_user_id, channel)``), the transactional
outbox and the sweep checkpoints.
"""
