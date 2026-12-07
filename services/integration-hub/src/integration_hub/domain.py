"""Pure domain models and the error-classification predicate (design §3.5, §9).

The retryable/non-retryable table (``connection-error``,
``target-timeout``, ``target-429``, ``target-5xx``, ``rate-limited``,
``mapping-timeout``, ``mapping-error``, ``hub-unavailable`` →
retryable; ``target-4xx``, ``target-redirect``, ``unknown-system``,
``unknown-operation``, ``ssrf-blocked``, ``mapping-not-active``,
``duplicate-external-ref`` → non-retryable) and the
``ConnectorResult``/``ConnectorError`` envelope models mirroring the
contract's seam schemas (business outcomes are ``200`` envelopes on the
seam, TMF ``Error`` on management).
"""
