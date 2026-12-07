"""The four plug-in transports behind one ``Transport`` interface (design §3.5).

``rest-sync``, ``rest-callback``, ``rest-poll`` and ``queue`` (SQS
``SendMessage`` / EventBridge ``PutEvents`` to the save-time-validated
``galaxy-*`` destinations only — F-02). All ``rest-*`` calls run
through the SSRF pinning transport with the entry's timeouts, registry
credentials fetched inside the call (never logged), forwarded
``Idempotency-Key`` + ``X-Correlation-Id`` and at most one immediate
connection retry (connect phase only).
"""
