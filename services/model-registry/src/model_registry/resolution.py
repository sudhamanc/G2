"""``resolveModelProfile`` — the agent-facing resolution operation (design §3
/§6, D2/D3 — task 4.3).

``GET /modelProfileResolution/{name}``: Cedar ``readModelRegistry`` (any
authenticated ``User``/``Client``), then the D3 sequence — look up by name,
the three distinguishable failures (``404 ProfileNotFound``,
``409 ProfileDeactivated``, ``409 SecretReferenceMissing``), and the runtime
configuration (no credential value, no mutation, no model call).
"""
