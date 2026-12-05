"""Demo publisher Lambda (task 5.1 — second build dispatch).

Input ``{eventType, subject, orderid?, mode: "normal"|"sweeper-demo"}``
(IAM-authenticated ``aws lambda invoke`` only — no function URL); writes
``demo_outbox`` rows via ``OutboxWriter`` and publishes via ``HubPublisher``
with an M2M token from Secrets Manager, publishing as ``urn:galaxy:demo``
(D10); ``sweeper-demo`` mode skips the immediate publish so the sweeper
recovers the row. Implemented in the second build dispatch (tasks 3.5–5.2).
"""
