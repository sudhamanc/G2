"""The health sweeper (design §6, D10).

One scheduled Lambda at a fixed 1-minute cadence; per invocation the
due entries (``health_checked_at IS NULL OR health_checked_at +
interval <= now()``) are checked with ``GET baseUrl + health.path``
through the SSRF guard, **exempt from the rate-limit bucket**. 2xx →
``healthy``; anything else → ``unhealthy`` + ``HubSystemUnhealthy``
metric + warning log. ``health_checked_at=now()`` either way; an
unhealthy system never blocks calls.
"""
