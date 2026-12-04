# Changelog

One entry per change, newest first. Capability names follow the OpenSpec
spec folders (AGENTS.md §2.1).

## add-identity-access (2026-12-04)

### Added

- **identity-access** (§2.1 capability): the platform's single identity and
  authorization service — one HTTP API (`galaxy-dev-identity`), TMF630-
  conformant, contract `contracts/openapi/identity-access.yaml`.
  - User sign-in through the authorization-code + PKCE flow (Cognito hosted
    UI, S256); machine-to-machine tokens via the client-credentials grant,
    with the client secret living only in Secrets Manager.
  - Platform-wide authentication, enforced handler-side so rejections keep
    the TMF `Error` body (401 reasons `MissingToken`/`InvalidToken`/
    `ExpiredToken`/`InvalidTokenType`/`InvalidAudience`); the health probe
    stays an unauthenticated bounded liveness probe, now reporting an opaque
    build identifier instead of a git SHA.
  - Fail-closed authorization through Verified Permissions (Cedar): deny →
    TMF 403, policy-service unavailable → TMF 503, both audited; even an
    audit-write failure keeps the request denied.
  - TMF672-shaped admin management (admin-only): `role`, `userRole`,
    `user` (list/get/deactivate) and the Galaxy-extended
    `customerAssignment` (PM-to-customer scoping, effective for the very next
    policy decision — no redeploy); idempotent commands (`Idempotency-Key`).
  - Customer-scoped demonstration collection (`demoCustomer`,
    `demoCustomerRecord`) with PM row filtering by assignment before
    serialization.
  - Audit trail (`auditEntry`, admin-only, append-only by convention):
    same-transaction entries for role/assignment/user changes plus
    `denied`/`failed` entries from the decision helper.
  - Infrastructure: `Galaxy-dev-Foundation` (shared DSQL cluster,
    `galaxy-idempotency` table) and `Galaxy-dev-Identity` (user pool, PKCE +
    M2M clients, Cedar policy store, HTTP API, migration and seed custom
    resources — migrations apply before seed at deploy).
  - `galaxy_common.auth` and `galaxy_common.policy` (additive py-common
    surface); `tmf_handler` authentication is now required-by-default
    (`auth=AuthConfig(...)` or `exempt=True`, else construction fails).
  - Act-3 demo script `scripts/demo-identity-access.py` (PKCE sign-in,
    scoped collection, 403, live assignment flip, M2M call).
  - Docs: `services/identity-access/README.md`,
    `packages/py-common/README.md` (auth/policy surface + auth contract),
    `docs/demo/add-identity-access.md`, `docs/runbooks/deploy-dev.md`
    (identity migrations-before-seed, identity/Foundation teardown, demo
    state reset).

## add-py-common-library (2026-12-04)

### Added

- **py-common** (shared platform library, not a §2.1 capability):
  - `galaxy_common` (`packages/py-common`): correlation-aware structured
    logging (correlation inherited/generated/validated, propagated across
    asynchronous boundaries), TMF630 base resource and error models with the
    standard status mapping and a contained TMF-shaped 500, Aurora DSQL access
    with bounded jittered OCC retry and a migration runner, transactional
    outbox with the CloudEvents 1.0 / TMF688 envelope
    (`galaxy.<component>.<TmfEventType>`, `correlationid`/`orderid`
    extensions), idempotent command handling (`Idempotency-Key` or natural
    key, principal-scoped, at-most-once side effects including concurrent
    duplicates), and secret hygiene (redaction filter + fail-closed payload
    guard).
  - `tmf_handler` factory: one decorator wires correlation, idempotency, TMF
    error mapping and contained 500 into every component handler.
  - `galaxy_common.testing`: test-only fakes (TM-05) — `FakeExecutor`,
    `InMemoryPublisher`, `make_api_event`, log-capture helpers and
    idempotency-table fixtures.
  - Sample handler (`services/sample-handler`): executable documentation of
    the conventions end to end (test-only scaffolding, not deployed).
  - Docs: `packages/py-common/README.md`,
    `services/sample-handler/README.md`,
    `docs/demo/add-py-common-library.md`.

## add-platform-baseline (2026-12-04)

### Added

- **Platform baseline** (shared platform infrastructure, no §2.1 capability):
  - CDK app (`infra/`) deploying to the dev environment in us-east-2:
    `Galaxy-dev-Baseline` stack with a health workload (API Gateway HTTP API
    → Python 3.13 arm64 Lambda), synth-time region-confinement and
    required-tags aspects, cdk-nag compliance gate, mandatory
    `project`/`env`/`component` tagging.
  - Health endpoint (`services/health`, `GET /health`, contract
    `contracts/openapi/health.yaml`): liveness probe returning
    `{"status":"ok","version":<git-sha>}`; the smoke-test target.
  - One-command repository tooling: uv workspace (Python) + npm workspaces
    (TypeScript) with glob auto-discovery; root `lint` / `typecheck` /
    `test` / `check` / `infra:check` / `smoke` scripts.
  - Post-deploy smoke test (`scripts/smoke-test.mjs`): polls the health
    endpoint until the contract is satisfied; the deploy gate.
  - Docs: `infra/README.md`, `services/health/README.md`, root `README.md`
    tooling section, `docs/runbooks/deploy-dev.md`,
    `docs/demo/add-platform-baseline.md`.