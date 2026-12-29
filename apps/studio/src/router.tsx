/**
 * Route tree (TanStack Router, code-based). The Studio shell contains the
 * reference-data route, the three order-operations routes, the umbrella-order
 * cockpit, the index redirect and the 404 route (design › UI › Routes and
 * screens).
 */
import { createRootRoute, createRoute, createRouter, Navigate } from '@tanstack/react-router';
import { RootLayout } from './routes/RootLayout';
import { NotFoundRoute } from './routes/NotFoundRoute';
import { ReferenceDataScreen } from '@/features/reference-data/ReferenceDataScreen';
import { OrdersScreen } from '@/features/order-operations/OrdersScreen';
import { OrderDetailScreen } from '@/features/order-operations/OrderDetailScreen';
import { FalloutQueueScreen } from '@/features/order-operations/FalloutQueueScreen';
import { UmbrellaCockpitScreen } from '@/features/umbrella-cockpit/UmbrellaCockpitScreen';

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

const ordersRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/operations/orders',
  component: OrdersScreen,
});

const orderDetailRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/operations/orders/$orderId',
  component: OrderDetailScreen,
});

const falloutRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/operations/fallout',
  component: FalloutQueueScreen,
});

const umbrellaOrdersRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/operations/umbrella-orders',
  component: () => <UmbrellaCockpitScreen />,
});

// Catch-all 404 route. NOTE: TanStack Router 1.171 parses the splat segment
// as `$` (a literal `*` would only ever match the path "/*") — verified
// against the installed version per AGENTS.md §8.9.
const notFoundRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '$',
  component: NotFoundRoute,
});

const routeTree = rootRoute.addChildren([
  indexRoute,
  referenceDataRoute,
  ordersRoute,
  orderDetailRoute,
  falloutRoute,
  umbrellaOrdersRoute,
  notFoundRoute,
]);

export { routeTree };

export const router = createRouter({ routeTree });

declare module '@tanstack/react-router' {
  interface Register {
    router: typeof router;
  }
}
