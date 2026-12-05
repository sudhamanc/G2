"""event_hub — the Galaxy event-hub component (add-event-hub).

The platform's TMF688 event hub: hub/listener registration, the
hub-boundary publish endpoint (ADR-0001 — the only write path to the
``galaxy-events`` bus), per-registration delivery provisioning (SQS queue +
DLQ + bus rule, ADR-0002), dead-letter list/inspect/redrive and the outbox
sweeper. Built on ``galaxy_common`` (outbox/envelope, DSQL access, TMF error
model, JWT auth, fail-closed Cedar authorization) and the delivered
``identity-access`` handler pattern.
"""
