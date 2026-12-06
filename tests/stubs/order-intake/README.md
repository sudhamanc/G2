# Order-intake stub (`tests/stubs/order-intake`)

Test-scoped stand-in for the product-ordering intake edge (design section 7,
HLD D6). The CPQ simulator's configurable `targetUrl` points here until
change 4 delivers the real endpoint; change 9 repoints the configuration with
no simulator change.

- Sync `POST /tmf-api/productOrderingManagement/v5/productOrder`: M2M Bearer
  (audience = the simulator's dedicated client id), minimal validation with a
  TMF-shaped 400 naming the offending item, 201 `acknowledged` with `Location`,
  dedupe on `Idempotency-Key` and `externalId`.
- `POST .../cancelProductOrder`: accepts any order reference (stub scope).
- Async: SQS queue + recorder consumer running the same idempotent handler.

**Retirement:** test infrastructure — deleted or retired when change 4 lands.
Full documentation lands with task 8.1 (tech-writer).
