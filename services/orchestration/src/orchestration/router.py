"""The ``orchestration.router`` Lambda — API Gateway HTTP API proxy entry.

First-segment routing over the 14 operations under
``/tmf-api/processFlowManagement/v4`` (8 TMF701-surface reads + 6
Galaxy-extension commands), handler-side Cognito JWT verification on every
route, the Cedar gate on all 14 (commands → ``orchestrationCommand``,
reads → ``viewOrchestrationData`` — m-1129/TM-ORCH-01, fail closed), and
the TMF error-model mapping (design › Error model). Implemented in task 4.1.
"""
