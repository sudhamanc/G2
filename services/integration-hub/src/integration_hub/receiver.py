"""The callback receiver pipeline (design §4.2).

``POST /callbacks/{systemId}``: system lookup (unknown/deleted → 404),
authentication per the entry's ``callback`` config — ``hmac-sha256``
(``X-Galaxy-Signature`` = HMAC-SHA256 over
``"<X-Galaxy-Timestamp>.<raw body>"``, epoch seconds, 5-minute window,
``hmac.compare_digest``) or ``oauth-bearer`` (introspection at
``callback.tokenUrl``, pinned to the registered host and fetched
through the SSRF guard — F-04; no JWT fallback, TM-IH-03) — then
operation match + ``externalRefPath`` extraction, response-mapping
validation and the §4.1 correlate-and-complete state machine.
"""
