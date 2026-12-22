/**
 * 404 route — every unknown path lands here (design › UI app-shell: the
 * minimal shell contains a 404 route).
 */
import { Link } from '@tanstack/react-router';

export function NotFoundRoute() {
  return (
    <div data-testid="not-found" className="flex flex-col items-start gap-3 rounded-lg border border-border bg-card px-6 py-10">
      <p className="text-sm font-semibold text-foreground">Page not found</p>
      <p className="text-sm text-muted-foreground">
        The page you requested does not exist in Galaxy Studio.
      </p>
      <Link
        to="/operations/reference-data"
        className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90"
      >
        Go to reference data
      </Link>
    </div>
  );
}
