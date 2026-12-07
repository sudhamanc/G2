"""HTTP router: first-segment dispatch + per-route auth (design §3.1).

Routes the 19 contract operations: management under
``/tmf-api/integrationHubManagement/v5`` (Cognito JWT + fail-closed
Cedar — commands and reads, F-01), the seam ``/invoke`` + ``/poll``
(M2M bearer + ``hub_caller`` gate) and the callback receiver
``/callbacks/{systemId}`` (per-entry HMAC or OAuth — never user
tokens). TMF-shaped 404 for unknown routes; ``resolve_correlation_id``
at the boundary.
"""
