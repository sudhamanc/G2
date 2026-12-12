"""EventSpec construction and publish ordering for the seven
``galaxy.orchestration.*`` event types (D12/D13, task 5.1).

``source = urn:galaxy:orchestration``, subject = the affected resource id,
extensions ``correlationid`` **and** ``orderid`` always, ``data.eventId`` ==
envelope ``id``; the milestone rule (a named step publishes exactly one
``PlanMilestoneReachedEvent``). ``OutboxWriter(table="orchestration_outbox")``
inside the same transaction as every change, ``assert_no_secrets`` on every
envelope before the row write (TM-ORCH-11), post-commit
``HubPublisher.publish`` with absorbed failure.
"""
