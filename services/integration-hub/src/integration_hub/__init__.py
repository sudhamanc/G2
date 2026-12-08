"""Galaxy integration hub (add-integration-hub).

The single outbound/inbound edge: system registry, four connector
transports, JSONata mappings, callback receiver with exactly-once
completion routing, SSRF pinning guard, rate limit, health checks and
the onboarding-wizard backend. Contract: ``contracts/openapi/
integration-hub.yaml``; seam: ADR-0016 (GALAXY_HUB_SEAM); completion
routing: ADR-0017.
"""
