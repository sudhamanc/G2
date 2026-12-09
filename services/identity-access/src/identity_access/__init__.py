"""Galaxy identity-access service.

One component folder, one HTTP API (``galaxy-dev-identity``): TMF672-shaped
admin resources (``role``, ``userRole``) plus Galaxy extensions (``user``,
``customerAssignment``, ``auditEntry``, ``demoCustomer``,
``demoCustomerRecord``), all TMF630-conformant.

Contract: ``contracts/openapi/identity-access.yaml``.

Handlers are plain event-driven Lambdas built on ``galaxy_common.tmf_handler``
with required-by-default authentication (``auth=AuthConfig(...)``) and
authorization through ``galaxy_common.policy.authorize`` (fail closed). There
are no durable executions in this change.
"""
