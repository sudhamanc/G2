"""The upstream-reporting client (service-ordering / product-ordering).

Reads the current service order (the event is a trigger, not a data source —
ADR-0015) and sends fulfillment reports (``firstActivity``, ``workComplete``,
``workPartial``, ``workFailed``, ``workMustStop``, ``assessmentComplete``,
``cancellationConfirmed``) with per-item ``pastPONR`` facts, keyed
``<planId>-<signal>-<generation>``. A ``409`` from the owning component is
logged and retried via redelivery, never fatal. Named-Client Cedar grants
(TM-ORCH-05).
"""
