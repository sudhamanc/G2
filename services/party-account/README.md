# party-account

Read-only TMF reference registry (TMF629 `customer`, TMF632 `partyRole`,
TMF666 `account`) projected from the registered party system of truth, plus
order party-context resolution, party-interaction recording and the
scheduled/on-demand projection sync. Change: `add-party-account`.

Full documentation (the 13-operation API surface, the sync mechanism, the
async channel message contract, the env vars and the M2M identity seam) lands
with the docs stage (task 10.1).

## Layout

- `src/party_account/` — the service package (design › §7 module layout)
- `migrations/` — DSQL migrations (one DDL statement per file)
- `outbox/` — the `party_account_outbox` DDL (derived from py-common's
  `OUTBOX_DDL`, table renamed)
- `tests/` — unit tests