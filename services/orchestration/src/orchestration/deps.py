"""Dependency seams for the orchestration handlers (design › Handlers).

Construction-injection seams the router, coordinator and durable execution
share: connection provider (DSQL), Verified Permissions client, hub /
upstream / catalog clients, idempotency gateway and dedupe table. Tests
replace every seam with a fake (the contract harness drives the real router
against these). Implemented in task 4.1.
"""
