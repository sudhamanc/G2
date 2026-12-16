# galaxy-fulfillment-core

The shared fulfillment-simulator engine (`add-fulfillment-simulators`,
design §4). The Cosmos and OSO simulators (`simulators/cosmos`,
`simulators/oso`) are thin shells over this library, parameterized by a
`VendorProfile` (resource names, paths, status vocabulary, seeded work
types). One suite, two voices: the conformance suite in `tests/` runs
against both profiles.

Modules: `profile`, `models`, `store`, `accept`, `plan`, `materialize`,
`scenario`, `rng`, `callback`, `signing`, `dispatch`, `config`, `history`,
`url_guard`, `router`, `errors`.

Full documentation lands with the docs stage (task 10.1).
