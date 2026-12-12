"""Environment configuration for the orchestration functions (design › Configuration).

Reads the env vars pinned by the design — ``GALAXY_DSQL_HOST``,
``GALAXY_DSQL_REGION``, ``GALAXY_DSQL_USER``, ``GALAXY_HUB_URL``,
``GALAXY_HUB_PUBLISH_URL``, ``GALAXY_HUB_API_URL``,
``GALAXY_SERVICE_ORDERING_API_URL``, ``GALAXY_PRODUCT_ORDERING_API_URL``,
``GALAXY_SERVICE_CATALOG_API_URL``, ``GALAXY_M2M_CLIENT_ID``,
``GALAXY_M2M_SECRET_NAME``, ``GALAXY_AUTH_TOKEN_ENDPOINT``,
``IDEMPOTENCY_TABLE_NAME``, ``GALAXY_DEDUPE_TABLE``,
``GALAXY_PLAN_ITEM_FUNCTION_ARN`` (qualified alias),
``GALAXY_JEOPARDY_RISK_THRESHOLD`` and ``GALAXY_ROLLOVER_MARGIN_DAYS``.
Configuration only — never secrets (Secrets Manager only, AGENTS.md §8.5).
Implemented in task 4.x (router/coordinator wiring).
"""
