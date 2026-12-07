# party simulator

The customer source of truth stand-in (ADR-0008 shape): a vendor-style data
API (customers, party roles, billing accounts) plus the admin-protected
control API (`/_sim/party/*` — scenario, configuration, seeding, reset).
Change: `add-party-account`.

Full documentation lands with the docs stage (task 10.1).

## Layout

- `src/party_simulator/` — the simulator package (design › §8)
- `tests/` — unit tests