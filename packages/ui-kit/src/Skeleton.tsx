/** Skeleton placeholder for loading states. */
export function Skeleton({ className = '' }: { className?: string }) {
  return <div aria-hidden="true" className={`animate-pulse rounded bg-muted ${className}`} />;
}