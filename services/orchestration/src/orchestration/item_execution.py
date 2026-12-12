"""The ``orchestration.plan-item`` durable function (ADR-0020) — one
execution per plan item.

``@durable_execution`` handler over the stable-tuple invoke payload
``{planItemId, executionGeneration, attempt}``. Named steps:
``load-context``, ``invoke-system`` (hub ``/invoke`` with
``<planItemId>-a<attempt>``; ``assert_no_secrets`` before persisting
``external_refs`` — TM-ORCH-06), ``wait-for-completion``
(``wait_for_callback``; every control payload re-validated against the
execution's own phase + PONR position — TM-ORCH-02), ``poll-for-completion``
(``wait_for_condition`` fallback), ``raise-jeopardy``, ``fallout``,
``wait-for-operator``, ``complete-item``, ``skip``, ``compensate``
(reversed named steps) and the rollover guard (``365d − elapsed − margin``;
``resume_state`` + self-invoke at generation ``g+1``). Code outside steps is
deterministic; no secrets or PII in step results. Implemented in tasks
6.5-6.7.
"""
