/**
 * Route tree (TanStack Router, code-based). Role-gated route guards render
 * inside the views (`RoleGate` from `cognito:groups`) — the UI is a
 * convenience; the API's 403 is the enforcement (design › UI).
 */
import { createRootRoute, createRoute, createRouter, Navigate } from '@tanstack/react-router';
import { RootLayout } from './routes/RootLayout';
import { QueueView } from './routes/QueueView';
import { GroupQueueView } from './routes/GroupQueueView';
import { FollowUpsView } from './routes/FollowUpsView';
import { OversightView } from './routes/OversightView';
import { OverdueView } from './routes/OverdueView';
import { ProjectDetailView } from './routes/ProjectDetailView';
import { ProjectStatusView } from './routes/ProjectStatusView';
import { DocumentsView } from '@/components/documents/DocumentsView';
import { DocumentDetailView } from '@/components/documents/DocumentDetailView';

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

const groupQueueRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/group-queue',
  component: GroupQueueView,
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

// Project status view (change add-vertical-slice-ui, task 3.5).
const projectStatusRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/projects/$projectId/status',
  component: ProjectStatusRouteComponent,
});

function ProjectStatusRouteComponent() {
  const { projectId } = projectStatusRoute.useParams();
  return <ProjectStatusView projectId={projectId} />;
}

// Documents area (change add-project-documents-and-notes): list + detail.
const documentsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/projects/$projectId/documents',
  component: DocumentsRouteComponent,
});

function DocumentsRouteComponent() {
  const { projectId } = documentsRoute.useParams();
  return <DocumentsView projectId={projectId} />;
}

const documentDetailRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/projects/$projectId/documents/$documentId',
  component: DocumentDetailRouteComponent,
});

function DocumentDetailRouteComponent() {
  const { projectId, documentId } = documentDetailRoute.useParams();
  return <DocumentDetailView projectId={projectId} documentId={documentId} />;
}

const routeTree = rootRoute.addChildren([
  indexRoute,
  queueRoute,
  groupQueueRoute,
  followUpsRoute,
  oversightRoute,
  overdueRoute,
  projectDetailRoute,
  projectStatusRoute,
  documentsRoute,
  documentDetailRoute,
]);

export { routeTree };

export const router = createRouter({ routeTree });

declare module '@tanstack/react-router' {
  interface Register {
    router: typeof router;
  }
}