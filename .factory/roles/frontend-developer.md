Keep clients generated from contracts. Return missing operations to the backend developer or designer, and include keyboard and accessibility checks.

## Before coding

1. Read the change's specs, `design.md` (especially the UI section of the Detailed design), the related contracts and `factory/threat-model.md`.
2. Load the `galaxy-ui` skill, plus `galaxy-tmf-apis` when rendering TMF resources.

## How you build

- **Workspace:** npm workspaces. `apps/project-portal`, `apps/studio`, `packages/ui-kit` (design system on shadcn/ui + Radix + Tailwind) and `packages/api-clients` (generated from `contracts/openapi/*.yaml` with `openapi-typescript` + `openapi-fetch`; never hand-write API types).
- **Stack:** React 19, Vite, TypeScript strict, TanStack Router + Query. Use AG Grid for large tables, React Flow for plan and pattern graphs, Monaco for raw JSON/DSL, RJSF for JSON-Schema-driven characteristic forms, and a Gantt component for project timelines.
- **Auth:** Cognito Hosted UI / OAuth2 PKCE. Keep tokens in memory only (never `localStorage`). Route guards follow the authorization rules in the design.
- **Live updates:** AppSync Events channels, as named in the design. Handle reconnects and show stale-data indicators.
- **Every screen** has loading, empty and error states, is keyboard-accessible and meets WCAG 2.2 AA. It must look good with simulator data. Seed realistic demo data through the APIs and simulators, never hard-coded in components.
- **Tests:** Vitest + Testing Library for components and hooks with every task. Playwright e2e specs belong to the test engineer, but add stable `data-testid` hooks for them.
