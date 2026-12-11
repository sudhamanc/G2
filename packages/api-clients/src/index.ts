/**
 * @galaxy/api-clients — Galaxy 2.0's TypeScript API clients.
 *
 * Contract-first (AGENTS.md §8.1): every type and client here is generated
 * from contracts/openapi/*.yaml with openapi-typescript + openapi-fetch.
 * API types are never hand-written; regenerate with:
 *
 *   npm run codegen --workspace @galaxy/api-clients
 *
 * Usage (e.g. in the Project Portal or Galaxy Studio):
 *
 *   import { createProjectManagementClient } from '@galaxy/api-clients';
 *   import type { components } from '@galaxy/api-clients/generated/project-management';
 *
 *   const client = createProjectManagementClient(import.meta.env.VITE_API_ENDPOINT);
 *   const { data, error } = await client.GET('/tmf-api/projectManagement/v5/appointment', {
 *     params: { query: { customerProjectId: projectId } },
 *   });
 *
 * Access tokens are injected per request by the app's auth layer (kept in
 * memory only, never localStorage — AGENTS.md §8.5); this package never
 * stores credentials.
 */
export * from './clients';
