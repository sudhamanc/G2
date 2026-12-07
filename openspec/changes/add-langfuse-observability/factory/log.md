# Factory log: add-langfuse-observability

## 1. scope+requirements · product-analyst · PASS · 2026-12-07T09:40Z
Single change (not initiative): product ADK agent tracing (ai-agents delta, 7 reqs) + factory process-side opencode plugin (new factory-observability capability, 6 reqs). Proposal + specs committed (ce357df), validate --strict passes. Branch rebased onto change/add-party-account base so board infra + ai-agents baseline are present (scope-1/scope-3 resolved).
- Issues: scope-2 — chat-shared Langfuse keys MUST be rotated by the human before go-live (tracked; building/testing against current keys allowed meanwhile).
- Decision: requirements gate met. Proceed to HLD (solution-architect).
