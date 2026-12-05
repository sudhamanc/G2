"""Outbox sweeper (task 3.6 — second build dispatch).

Scheduled handler (plain Lambda, no ``tmf_handler``, own IAM role) iterating
``GALAXY_OUTBOX_TABLES`` (each name validated against ``^[a-z_][a-z0-9_]*$``
before interpolation), eligibility SQL (``published_at IS NULL AND created_at
< now() - 60s`` bounded delay, ``NOT EXISTS`` quarantined exclusion,
``LIMIT 100`` ordered by ``created_at``), per-row ``publish_envelope()``,
conditional ``published_at`` update, ``event_sweep_state`` attempt tracking
with quarantine after 5 consecutive failures, success clears the state row,
and metrics/logs (``SweptRows``, ``RepublishedRows``, ``PublishFailures``,
``QuarantinedRows``).

Implemented in the second build dispatch (tasks 3.5–5.2); the module exists
in this dispatch so the package skeleton matches the design (design ›
Handlers — service layout).
"""
