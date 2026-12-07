"""The callback-correlation store (design §2.2, §4.1, §4.3; ADR-0012).

``galaxy-hub-callback-correlation`` access: the state-machine
primitives — conditional ``PutItem attribute_not_exists(pk)`` at invoke
registration, conditional completion ``UpdateItem WHERE state='pending'``
(the exactly-once point), audit-only ``PutItem`` for unknown/late refs
(202), the late-registration adoption path and the delivery sweeper's
scan filter ``state='completed' AND delivered=false AND
nextAttemptAt<=now``. TTL ``now + GALAXY_CORRELATION_TTL_DAYS``.
"""
