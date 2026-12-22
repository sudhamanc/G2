/**
 * Route tree (TanStack Router, code-based). The minimal Studio shell
 * (design › UI app-shell decision tree, branch A) contains ONLY: the
 * reference-data route, the index redirect and the 404 route — nothing
 * pre-built for other Studio areas.
 */
import { createRootRoute, createRoute, createRouter, Navigate } from '@tanstack/react-router';
import { RootLayout } from './routes/RootLayout';
import { NotFoundRoute } from './routes/NotFoundRoute';
import { ReferenceDataScreen } from '@/features/reference-data/ReferenceDataScreen';

const rootRoute = createRootRoute({
  component: RootLayout,
});

const indexRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/',
  component: () => <Navigate to="/operations/reference-data" />,
});

const referenceDataRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/operations/reference-data',
  component: ReferenceDataScreen,
});

// Catch-all 404 route. NOTE: TanStack Router 1.171 parses the splat segment
// as `$` (a literal `*` would only ever match the path "/*") — verified
// against the installed version per AGENTS.md §8.9.
const notFoundRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '$',
  component: NotFoundRoute,
});

const routeTree = rootRoute.addChildren([indexRoute, referenceDataRoute, notFoundRoute]);

export { routeTree };

export const router = createRouter({ routeTree });

declare module '@tanstack/react-router' {
  interface Register {
    router: typeof router;
  }
}
