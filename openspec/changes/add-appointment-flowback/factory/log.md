# Factory log: add-appointment-flowback

## 1. requirements · product-analyst · PASS · 2026-12-14T07:41:09Z
Scoped by consolidation roadmap row 20. Change created: proposal.md + strictly-additive deltas project-management (4 reqs: idempotent ingestion into single appointment view, lifecycle flowback, rejection/audit paths, unchanged scoping) and integration-hub (3 reqs: receive/authenticate/map inbound notifications, republish under TMF646 names with hub as source). OM-PM-51 covered; strict validation green. Decision m-1484.
- Artifacts: openspec/changes/add-appointment-flowback/proposal.md,openspec/changes/add-appointment-flowback/specs
- Issues: none
- Decision: Gate PASS; dispatch HLD (solution-architect)
## 2. hld · solution-architect · PASS · 2026-12-14T10:09:50Z
HLD PASS: distinct authenticated hub ingress (POST /notifications/{systemId}, per-entry HMAC/OAuth, no correlation lookup) maps vendor payloads via active JSONata notification mapping and publishes exactly one TMF646 event per notification under boundary-enforced source urn:galaxy:integration-hub; hub becomes a producer (new hub_outbox + GALAXY_OUTBOX_TABLES + publisher M2M + Cedar permit — reverses delivered hub D13, scoped); exactly-once via dedupe triple (system_id, external_ref, notification_id) committed with outbox row. PM ingests idempotently (dedup eventId + (source_system_id, source_external_ref) match), forward-only lifecycle with confirmed-state reschedules, rejected-flowback audit, unchanged scoping; native mutation of external records refused 409 (external-system-authoritative). Deviation from proposal's 'no registry model change' assumption is documented. ADRs 0030/0031. validate green; m-1484 answered (m-1522), decision m-1523; minor red-flag m-1524 (Cosmos sim not yet built).
- Artifacts: openspec/changes/add-appointment-flowback/design.md
- Issues: none
- Decision: Gate PASS; dispatch LLD. Note: registry-model deviation + hub-as-producer are real design decisions to carry into LLD/threat-model.
