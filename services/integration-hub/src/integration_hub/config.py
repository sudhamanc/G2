"""Environment configuration (design §8.4).

Reads the hub's env vars with the delivered naming pattern: DSQL
connection, the two hub DynamoDB tables, the shared idempotency table,
the OpenAPI bucket, ``GALAXY_MAPPING_TIMEOUT_MS`` (default 2000),
``GALAXY_CORRELATION_TTL_DAYS`` (default 7), the delivery-sweeper
bounds (``GALAXY_DELIVERY_*``) and ``GALAXY_HUB_AUDIENCE_CLIENT_IDS``.
No secrets here — secrets live only in Secrets Manager (D12).
"""
