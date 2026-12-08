# `simulators/nrm` — the NRM simulator (the billing system of record stand-in)

Scaffold (change `add-nrm-simulator-and-billing-bridge`, tasks 1.3). The full
README lands with the docs task (group 11, deferred to post-build).

The simulator stands in for Netcracker Revenue Management with a deliberately
**vendor-style** API (its own shapes, vendor-style errors — the registry's
JSONata mappings do the TMF666/TMF678 translation), seeded demo billing
accounts, idempotent charge start/stop, five scripted scenarios
(`happy`, `slow`, `reject-charge-start`, `late-confirmation`, `down`),
deterministic seeded replay and an admin-protected control API under
`/_sim/nrm`. It publishes no hub events (CPQ precedent).

Contract: `contracts/openapi/simulators/nrm.yaml`.
