/**
 * RouteLoading — the lazy-chunk pending skeleton the router shows while an
 * admin screen chunk downloads and before its first read starts (design › UI ›
 * Navigation, route map and role matrix: `pendingComponent: RouteLoading`).
 * Same shape as the table loading state so no layout shift occurs when the
 * screen replaces it; keyboard and screen-reader users hear `role="status"`.
 */
import { Skeleton } from '@galaxy/ui-kit';

export function RouteLoading() {
  return (
    <div
      data-testid="route-loading"
      role="status"
      aria-label="Loading screen"
      className="flex flex-col gap-4"
    >
      <Skeleton className="h-6 w-1/3" />
      <Skeleton className="h-4 w-2/3" />
      <Skeleton className="h-24 w-full" />
    </div>
  );
}
