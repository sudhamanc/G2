"""Galaxy CPQ simulator (simulators/cpq).

The platform's first delivered simulator (ADR-0008): a deployable stand-in for
the sales CPQ system that submits multi-site, template-built, idempotent
TMF622 v5 ``ProductOrder`` resources to a configurable order-intake target
over sync REST and an async channel, recording every submission.

Modules:

- :mod:`cpq_simulator.config` — environment configuration (auth, table, M2M);
- :mod:`cpq_simulator.deps` — injectable dependency seams;
- :mod:`cpq_simulator.domain` — pure scenario scripts, seeded RNG, retry
  policy, budget guard, identity resolution and the order builders;
- :mod:`cpq_simulator.url_guard` — the SSRF guard for the target URL;
- :mod:`cpq_simulator.store` — the ``cpq-simulator-state`` DynamoDB store;
- :mod:`cpq_simulator.m2m` — the dedicated M2M token exchange;
- :mod:`cpq_simulator.target_client` — the sync target client and async
  channel send;
- :mod:`cpq_simulator.seed` — the get-or-create seeded state;
- :mod:`cpq_simulator.router` — the Lambda entry point and control-API
  handlers (base path ``/_sim/cpq``).
"""
