/**
 * Route tree (TanStack Router, code-based). Role-gated route guards render
 * inside the views (`RoleGate` from `cognito:groups`) — the UI is a
 * convenience; the API's 403 is the enforcement (design › UI).
 */
import { createRootRoute, createRoute, createRouter, Navigate } from '@tanstack/react-router';
import { RootLayout } from './routes/RootLayout';
import { QueueView } from './routes/QueueView';
import { FollowUpsView } from './routes/FollowUpsView';
import { OversightView } from './routes/OversightView';
import { OverdueView } from './routes/OverdueView';
import { ProjectDetailView } from './routes/ProjectDetailView';

const rootRoute = createRootRoute({
  component: RootLayout,
});

const indexRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/',
  component: () => <Navigate to="/follow-ups" />,
});

const queueRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/queue',
  component: QueueView,
});

const followUpsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/follow-ups',
  component: FollowUpsView,
});

const oversightRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/oversight',
  component: OversightView,
});

const overdueRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/overdue',
  component: OverdueView,
});

const projectDetailRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/projects/$projectId',
  component: ProjectDetailRouteComponent,
});

function ProjectDetailRouteComponent() {
  const { projectId } = projectDetailRoute.useParams();
  return <ProjectDetailView projectId={projectId} />;
}

const routeTree = rootRoute.addChildren([
  indexRoute,
  queueRoute,
  followUpsRoute,
  oversightRoute,
  overdueRoute,
  projectDetailRoute,
]);

export { routeTree };

export const router = createRouter({ routeTree });

declare module '@tanstack/react-router' {
  interface Register {
    router: typeof router;
  }
}