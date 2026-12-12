"""The ``orchestration.coordinator`` Lambda — plain, event-driven (no durable
execution at order level, so orders can stay open past 12 months).

SQS ESM entry over the hub delivery queue (batch 10,
``ReportBatchItemFailures``) with the pinned envelope validation
(TM-ORCH-04: ``source`` checked against the registration's expected
component, ``type`` against the known contracted set — anything else is a
permanent reject: logged + acked, never executed, never retried), dedupe
claim on the shared dedupe table, and the plan-build / advance / amendment
/ cancellation branches. Events are triggers only: every branch re-reads
state from DSQL. Implemented in tasks 6.1-6.4.
"""
