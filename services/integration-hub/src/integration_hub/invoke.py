"""The invoke pipeline (design §3.2) behind ``POST /invoke`` and the test call.

Twelve ordered steps: parse/validate, M2M auth + ``hub_caller`` gate,
idempotency wrap (D5 — a ``failed`` result does not consume the key),
registry + active-mapping reads (no invoke-path cache, D6), SSRF guard,
rate limit, request mapping, target call, response handling,
correlation registration before the response returns (race close) with
the F-06 ``callbackId`` durable-only rule, result envelope. Every
business outcome is a ``200`` envelope (D4).
"""
