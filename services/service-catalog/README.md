# `services/service-catalog` — the service catalog component

TMF633 v5 service specifications (CFS/RFS), versioned decomposition rules,
fulfillment patterns with dry run, deterministic decomposition evaluation and
transactional-outbox events. Change: `add-service-catalog`.

Contracts: [`contracts/openapi/service-catalog.yaml`](../../contracts/openapi/service-catalog.yaml),
[`contracts/asyncapi/service-catalog.yaml`](../../contracts/asyncapi/service-catalog.yaml).
Design: [`openspec/changes/add-service-catalog/design.md`](../../openspec/changes/add-service-catalog/design.md).
Pure DSL logic lives in [`packages/fulfillment-dsl`](../../packages/fulfillment-dsl).

Status: skeleton (task 1.3); modules are filled in by groups 2–5.
