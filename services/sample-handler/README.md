# sample-handler — executable documentation of the galaxy_common conventions

**Test-only scaffolding, not a deployed feature.** This workspace exists to
prove — with runnable tests — that a component built on `galaxy_common`
inherits the platform's conventions end to end, with no AWS: correlation-aware
logging, TMF-shaped errors, the transactional outbox, and idempotent duplicate
handling. It has no CDK stack, no API Gateway, no public contract, and no
deployed edge. If it grows business logic, it has drifted from its purpose.

## What it demonstrates

One command, `POST /sample-orders` with body `{"externalId", "name"}`, built
exactly the way every future component will be built:

| Convention | Where it shows |
|---|---|
| Handler factory | `tmf_handler(create_sample_order, idempotency=IdempotencySpec(...), handler_name="sample-orders")` — the business function stays thin |
| Correlation | inbound `X-Correlation-Id` inherited, on every log record, echoed on the response (`test_correlation_in_logs_and_echoed`) |
| TMF error shape | invalid body → 400 with `code`/`reason`, never a raw stack trace (`test_invalid_body_maps_to_400_tmf_shape`) |
| Contained 500 (RC-02) | `SAMPLE_FORCE_BOOM=true` env or a `boom` body flag raises an unmapped exception → TMF-shaped 500 with no internal detail (`test_force_boom_contained_500`) |
| Idempotency | duplicate submission under the same key returns the original result with exactly one side effect, one outbox row, one published envelope (`test_duplicate_returns_original_result`) |
| Natural-key backstop | duplicate `externalId` under a *different* key → unique-index violation mapped to 409 `AlreadyProcessed` (`test_duplicate_external_id_under_different_key_409`) |
| OCC retry | a scripted serialization conflict is retried by `db.transaction()` and succeeds (`test_scripted_occ_conflict_retried`) |
| Atomic outbox | one `db.transaction()` inserts `sample_order` (state `accepted`) **and** its outbox row; after commit the envelope is published (`galaxy.sample.SampleOrderCreateEvent`) |

All external edges are faked/moto'd — `FakeExecutor` (in-memory DSQL), moto
DynamoDB (idempotency table), `InMemoryPublisher` — so the suite runs anywhere.

## Run the tests

```bash
uv sync                                        # repo root, once
cd services/sample-handler
uv run pytest -q                               # 6 passing
```

The suite needs no AWS credentials and no deployed environment; the test
conftest sets the environment the module reads at import time
(`IDEMPOTENCY_TABLE_NAME`, `POWERTOOLS_SERVICE_NAME`, `GALAXY_ALLOW_TESTING_IMPORT=1`).

## How a future component copies the pattern

1. Create `services/<component>/` with a `pyproject.toml` depending on
   `galaxy-common` (`[tool.uv.sources] galaxy-common = { workspace = true }`) —
   the root tooling picks it up automatically, no configuration change.
2. Write one thin business function (`TmfRequest → TmfResponse`) that does its
   domain work inside `db.transaction()` and writes its outbox row with
   `OutboxWriter.write` on the same connection.
3. Wrap it with `tmf_handler(...)`, declaring an `IdempotencySpec` (natural key
   such as CPQ `externalId`; the `Idempotency-Key` header takes precedence).
4. Point its tests at fakes from `galaxy_common.testing` (test-only, TM-05) and
   moto — never at a deployed environment.

See `docs/demo/add-py-common-library.md` for the walkthrough.

## Links

- Library: `packages/py-common/README.md`
- Spec: `openspec/changes/archive/2026-12-04-add-py-common-library/specs/py-common/spec.md`
  (requirement "Sample handler demonstrates the conventions end to end")
- Design: `openspec/changes/archive/2026-12-04-add-py-common-library/design.md` (Handlers table)