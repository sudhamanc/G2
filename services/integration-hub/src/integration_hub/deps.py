"""Dependency seams for the router (constructor-injected, testable).

One factory per external dependency the handlers touch: the DSQL
connection provider, the DynamoDB resources (correlation + rate-limit
tables), Secrets Manager, S3, the Cognito JWKS verifier, the Verified
Permissions client, the idempotency gateway and the clock. Tests swap
these (design §10); handlers stay thin.
"""
