"""model_registry — the Galaxy model-registry component (add-model-registry).

The platform's single place to hold, validate and hand out
**bring-your-own-model** configuration (AGENTS.md §2.5): named **model
profiles** (provider, base URL, model id, auth type, a **secret reference** —
never the credential value — timeouts, max tokens, fallback), name-keyed
**resolution** for authenticated callers with three distinguishable failure
modes, **agent-to-profile bindings** rebindable at runtime with no deploy, an
admin-gated bounded **connectivity probe**, **hub events** through the
transactional outbox and an admin-readable **audit trail**.

Module layout (design §9):

- :mod:`model_registry.config` — environment configuration (auth, base path,
  the connectivity-test timeout, the model-secret prefix).
- :mod:`model_registry.deps` — injectable dependency seams (DSQL, Cedar,
  Secrets Manager, the hub publisher, the probe's resolver/transport).
- :mod:`model_registry.router` — the single path-dispatching Lambda entry.
- :mod:`model_registry.profiles` — the eight profile handlers.
- :mod:`model_registry.resolution` — ``resolveModelProfile`` (the D3 sequence).
- :mod:`model_registry.bindings` — the five binding handlers.
- :mod:`model_registry.audit` — the two admin-only audit handlers.
- :mod:`model_registry.domain` — validation, the cycle-safe fallback walk,
  the resolution sequence and the SSRF-guarded connectivity probe.
- :mod:`model_registry.events` — EventSpec construction + outbox write +
  publish ordering.
- :mod:`model_registry.m2m` — the dedicated M2M token provider.
"""
