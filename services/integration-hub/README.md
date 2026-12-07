# integration-hub

Galaxy's single outbound/inbound edge (change `add-integration-hub`):
system registry, four connector transports, JSONata mappings, callback
receiver with exactly-once completion routing, SSRF pinning guard,
rate limit, health checks and the onboarding-wizard backend.

Contract: `contracts/openapi/integration-hub.yaml` (19 operations —
management under `/tmf-api/integrationHubManagement/v5`, the seam
`/invoke` + `/poll`, the callback receiver `/callbacks/{systemId}`).
Seam contract: ADR-0011 (`GALAXY_HUB_SEAM`); completion routing:
ADR-0012. Design: `openspec/changes/add-integration-hub/design.md`.

> **Status:** scaffolding (build group 1). Modules are implemented in
> groups 2–6; this README is completed by task 9.1.