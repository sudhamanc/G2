# @galaxy/api-clients

Galaxy 2.0's TypeScript API clients — **contract-first** (AGENTS.md §8.1): every
type and client in this package is generated from `contracts/openapi/*.yaml`
with [openapi-typescript](https://github.com/openapi-ts/openapi-typescript)
(types) and [openapi-fetch](https://github.com/openapi-ts/openapi-typescript/tree/main/packages/openapi-fetch)
(typed clients). **API types are never hand-written** — the contract is the
single source of truth.

## Regenerate

```bash
npm run codegen --workspace @galaxy/api-clients
```

This reads every contract under `contracts/openapi/` (top-level `*.yaml` plus
`simulators/*.yaml`), emits runtime-free types into `src/generated/<slug>.ts`,
and rewrites `src/clients.ts` with one typed client factory per contract.
Generated files are committed so consumers always have them; rerun codegen
after any contract change and commit the result.

## Use

```ts
import { createProjectManagementClient } from '@galaxy/api-clients';
import type { components } from '@galaxy/api-clients/generated/project-management';

const client = createProjectManagementClient(apiEndpoint); // from app config, never hard-coded

const { data, error, response } = await client.GET('/tmf-api/projectManagement/v5/appointment', {
  params: { query: { customerProjectId: projectId, limit: 25 } },
});
```

- Each factory takes the API endpoint (`baseUrl`) and optional
  [openapi-fetch `ClientOptions`](https://github.com/openapi-ts/openapi-typescript/tree/main/packages/openapi-fetch)
  (custom `fetch`, headers, serializers, middleware).
- Schema types are reachable per contract via the `@galaxy/api-clients/generated/<slug>`
  subpath export (e.g. `components['schemas']['Appointment']`).
- Auth: inject the Cognito access token per request from the app's auth layer.
  Tokens stay **in memory only** — this package never stores credentials
  (AGENTS.md §8.5).

## Checks

```bash
npm run typecheck --workspace @galaxy/api-clients   # tsc --strict (includes tests/typed-client.smoke.ts,
                                                     # a compile-time proof the generated client matches the contract)
npm run lint --workspace @galaxy/api-clients        # eslint (generated files excluded)
npm run test --workspace @galaxy/api-clients        # node:test smoke test: generated output tracks the contract
```
