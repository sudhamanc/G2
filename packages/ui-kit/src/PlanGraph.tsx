/**
 * PlanGraph — minimal plan-graph presentation (an ordered dependency view of
 * plan items with state, jeopardy, PONR and generation badges).
 * No graph library; every label is a React text node (threat-model I4, XSS).
 */
import { StatusBadge } from './StatusBadge';

export interface PlanGraphItem {
  id: string;
  stepId?: string | null;
  stepName?: string | null;
  state: string;
  dependsOn?: string[];
  ponr?: boolean;
  pastPONR?: boolean;
  jeopardy?: boolean;
  patternId?: string | null;
  patternVersion?: number | null;
  attempt?: number | null;
}

export interface PlanGraphProps {
  items: readonly PlanGraphItem[];
  generation?: number | null;
  planState?: string | null;
  planJeopardy?: boolean;
  specification?: string | null;
  testIdPrefix?: string;
}

/**
 * Stable Kahn topological sort: dependencies come before their dependants and
 * ties are broken by input order. Items left in a cycle are appended in input
 * order.
 */
export function dependencyOrder(items: readonly PlanGraphItem[]): PlanGraphItem[] {
  const present = new Set(items.map((item) => item.id));
  const dependenciesOf = new Map<string, Set<string>>();
  const pendingDependencies = new Map<string, number>();

  for (const item of items) {
    const deps = new Set((item.dependsOn ?? []).filter((dep) => present.has(dep)));
    dependenciesOf.set(item.id, deps);
    pendingDependencies.set(item.id, deps.size);
  }

  const remaining = new Set(items.map((item) => item.id));
  const ordered: PlanGraphItem[] = [];

  while (remaining.size > 0) {
    const next = items.find((item) => remaining.has(item.id) && (pendingDependencies.get(item.id) ?? 0) === 0);
    if (!next) {
      break;
    }
    ordered.push(next);
    remaining.delete(next.id);
    for (const other of items) {
      if (remaining.has(other.id) && dependenciesOf.get(other.id)?.has(next.id)) {
        pendingDependencies.set(other.id, (pendingDependencies.get(other.id) ?? 1) - 1);
      }
    }
  }

  for (const item of items) {
    if (remaining.has(item.id)) {
      ordered.push(item);
    }
  }

  return ordered;
}

const CHIP_CLASS =
  'inline-flex items-center rounded-full border border-border bg-muted px-2 py-0.5 text-xs font-medium text-foreground';

function stepLabel(item: PlanGraphItem): string {
  return item.stepName ?? item.stepId ?? item.id;
}

export function PlanGraph({
  items,
  generation,
  planState,
  planJeopardy,
  specification,
  testIdPrefix = 'plan',
}: PlanGraphProps) {
  const prefix = testIdPrefix;
  const itemById = new Map(items.map((item) => [item.id, item]));

  if (items.length === 0) {
    return (
      <div data-testid={`${prefix}-graph`}>
        <p data-testid={`${prefix}-graph-empty`} className="text-sm text-muted-foreground">
          No plan items in this plan.
        </p>
      </div>
    );
  }

  return (
    <div data-testid={`${prefix}-graph`} className="flex flex-col gap-3">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        {generation != null ? (
          <span data-testid={`${prefix}-generation`} className="font-medium text-foreground">
            Generation {generation}
          </span>
        ) : null}
        {planState ? <StatusBadge status={planState} testId={`${prefix}-state`} /> : null}
        {planJeopardy ? (
          <StatusBadge status="jeopardy" label="In jeopardy" testId={`${prefix}-jeopardy`} />
        ) : null}
        {specification ? (
          <span data-testid={`${prefix}-specification`} className="text-muted-foreground">
            {specification}
          </span>
        ) : null}
      </div>
      <ol className="flex flex-col gap-2">
        {dependencyOrder(items).map((item) => {
          const deps = item.dependsOn ?? [];
          return (
            <li
              key={item.id}
              data-testid={`${prefix}-item-${item.id}`}
              className="flex flex-col gap-1.5 rounded-lg border border-border bg-card px-4 py-3"
            >
              <div className="flex flex-wrap items-center gap-2">
                <span data-testid={`${prefix}-item-step-${item.id}`} className="text-sm font-medium text-foreground">
                  {stepLabel(item)}
                </span>
                <StatusBadge status={item.state} testId={`${prefix}-item-state-${item.id}`} />
                {item.jeopardy === true ? (
                  <StatusBadge status="jeopardy" label="In jeopardy" testId={`${prefix}-item-jeopardy-${item.id}`} />
                ) : null}
                {item.ponr === true ? (
                  <span
                    data-testid={`${prefix}-item-ponr-${item.id}`}
                    role="img"
                    aria-label="Point of no return"
                    className={CHIP_CLASS}
                  >
                    PONR
                  </span>
                ) : null}
                {item.pastPONR === true ? (
                  <span data-testid={`${prefix}-item-past-ponr-${item.id}`} className={CHIP_CLASS}>
                    Past PONR
                  </span>
                ) : null}
                {item.patternId && item.patternVersion != null ? (
                  <span data-testid={`${prefix}-item-pattern-${item.id}`} className="text-xs text-muted-foreground">
                    {`${item.patternId} v${item.patternVersion}`}
                  </span>
                ) : null}
                {item.attempt != null ? (
                  <span data-testid={`${prefix}-item-attempt-${item.id}`} className="text-xs text-muted-foreground">
                    Attempt {item.attempt}
                  </span>
                ) : null}
              </div>
              <div
                data-testid={`${prefix}-item-depends-${item.id}`}
                className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground"
              >
                {deps.length === 0 ? (
                  <span>No dependencies</span>
                ) : (
                  <>
                    <span>Depends on</span>
                    {deps.map((depId) => {
                      const depItem = itemById.get(depId);
                      return (
                        <span key={depId} className={CHIP_CLASS}>
                          {depItem ? stepLabel(depItem) : depId}
                        </span>
                      );
                    })}
                  </>
                )}
              </div>
            </li>
          );
        })}
      </ol>
    </div>
  );
}
