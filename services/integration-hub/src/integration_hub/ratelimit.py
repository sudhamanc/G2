"""Per-system token bucket in DynamoDB (design §3.4, D9).

Read-modify-write with OCC: refill ``min(burst, tokens + elapsed *
requestsPerSecond)``, reject below 1 as retryable ``rate-limited``,
conditional ``UpdateItem`` on ``version`` with one retry then reject.
Health checks are exempt (design §6); the endpoint is never called
beyond the limit.
"""
