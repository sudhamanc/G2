"""Registry service (design §1, §2.1).

Create/get/patch/delete/list of registry entries with save-time
validation: kebab-case ids, conditional requirements per auth/callback/
operation shape, inline-secret rejection (``400 InlineSecretValue``),
secret-ARN namespace check, https-only SSRF-validated ``baseUrl`` with
token URLs pinned to the registered host (F-04), queue-destination
``galaxy-*`` pattern (F-02), the closed PATCH allow-list (TM-IH-25)
and the versioned audit write (D6).
"""
