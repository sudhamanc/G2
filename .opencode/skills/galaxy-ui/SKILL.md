---
name: Galaxy UI
description: Design and engineering guide for Galaxy's two React apps, the Project Portal (customer project managers) and Galaxy Studio (catalog, workflow designer, integrations, operations, admin). Covers information architecture, the design system, live updates, auth, accessibility and test hooks. Load for any UI work.
---

# Galaxy UI

The UI is what the showcase audience sees. It must look and behave like a premium enterprise product: calm, dense but readable, fast and live.

## Apps and information architecture

**Project Portal** (`apps/project-portal`, for CPMs; later possibly customer-facing):
- `/portfolio`: my customers and projects with RAG health, upcoming milestones, items in jeopardy and quick filters.
- `/projects/:projectId`:
  - Overview (health, key dates, open RAID);
  - Timeline (a Gantt of milestones from the plan);
  - Sites (a **site × service matrix** with a status per cell);
  - Orders;
  - RAID;
  - Tasks & appointments;
  - Documents;
  - Reports (export PDF/Excel, scheduled emails).
- `/projects/:projectId/sites/:siteId`: live per-site timeline from fulfillment events, current step, owner, ETA and jeopardy reason.
- A **project-status agent** chat panel on project and site pages.

**Galaxy Studio** (`apps/studio`, internal):
- `/catalog/products`, `/catalog/services`: spec editors with characteristics (JSON-Schema forms), version lifecycle (draft → test → active → retired) and version diff.
- `/catalog/decomposition`: rule editor with a JSONata preview against sample orders.
- `/patterns`: **visual fulfillment-pattern designer** (React Flow), with a step palette (call, wait for event, for-each site, manual task, approval, timer, sub-pattern), per-step retry/timeout/PONR panels, JSON/YAML view (Monaco), **dry run** and promotion.
- `/integrations`: system registry, the **onboarding wizard** (register → upload OpenAPI → agent-proposed mappings → test call → bind to a step), health and the simulator/live toggle.
- `/operations`: order search, order detail with a **live plan graph**, fallout queue (retry/skip/compensate/cancel with a confirmation and audit), DLQ viewer and redrive, event timeline.
- `/admin`: users and roles, PM-to-customer assignments, **model registry** (profiles, write-only key entry, test connection, agent bindings) and audit log.
- A **galaxy-copilot** chat panel available globally.

## Design system (`packages/ui-kit`)

- shadcn/ui + Radix primitives + Tailwind with design tokens: color, spacing, radius and typography as CSS variables, with light and dark themes.
- **Status colors** (consistent everywhere):
  - completed: green;
  - in progress: blue;
  - waiting or pending: slate;
  - jeopardy: amber;
  - fallout or failed: red;
  - cancelled: gray.
- **Status is never conveyed by color alone.** Always add an icon and a label.
- **Shared components:** `StatusBadge`, `HealthPill`, `Timeline`, `PlanGraph`, `SiteServiceMatrix`, `DataTable` (AG Grid wrapper), `JsonEditor`, `SchemaForm`, `ConfirmAction`, `EmptyState`, `ErrorState`, `AgentChatPanel`.
- Charts follow a single consistent palette and are accessible (labels and tooltips, no rainbow).

## Data and live updates

- Use only the generated clients from `packages/api-clients` (`openapi-typescript` + `openapi-fetch`) with TanStack Query.
- Live updates come from AppSync Events channels, for example `/projects/{projectId}`, `/orders/{orderId}` and `/ops/fallout`. On an event, patch the query cache or invalidate it. Show a "live" indicator and a stale banner on disconnect.
- Never poll faster than every 30 s as a fallback.

## Auth

- Cognito OAuth2 Authorization Code + PKCE. Tokens are kept **in memory only**, with silent renew.
- Route guards and UI affordances follow the roles and Verified Permissions decisions returned by the API. The UI is never the only enforcement.

## Quality bar

- Every view has loading skeleton, empty, error (with retry and correlation id) and permission-denied states.
- WCAG 2.2 AA: keyboard navigation, focus management in dialogs, aria labels and contrast. Test with axe in component tests.
- Performance: route-level code splitting, virtualized large grids, and no layout shift on live updates.
- Stable `data-testid` attributes on interactive elements and key status displays for Playwright.
- Demo data comes from simulators and seed APIs, never hard-coded in components.
