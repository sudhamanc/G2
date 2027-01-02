/**
 * AuditFilters — the platform audit filter form (design › UI › Audit trail
 * screen, › Forms and validation; task 2.4).
 *
 * Draft vs applied: typing edits only the local draft and issues no read;
 * Apply builds the `PlatformAuditFilters` (trimmed `actor`/`action`, chosen
 * `outcome`, `datetime-local` window converted to UTC ISO 8601 with empty or
 * unparsable values omitted) and hands it to the screen; Clear resets the draft
 * and asks the screen to reset the applied filters.
 */
import { useState, type FormEvent } from 'react';
import type { AuditOutcome, PlatformAuditFilters } from '@/features/admin-common/adminQueryKeys';
import { toUtcIso } from './auditTrailFormat';

export interface AuditFiltersProps {
  /** Called with the filters built from the draft when Apply is pressed. */
  onApply: (filters: PlatformAuditFilters) => void;
  /** Called when Clear is pressed so the screen can reset the applied filters. */
  onClear: () => void;
}

interface DraftFilters {
  actor: string;
  action: string;
  outcome: AuditOutcome | '';
  /** Raw `datetime-local` value in local time, or ''. */
  createdFrom: string;
  /** Raw `datetime-local` value in local time, or ''. */
  createdTo: string;
}

const EMPTY_DRAFT: DraftFilters = {
  actor: '',
  action: '',
  outcome: '',
  createdFrom: '',
  createdTo: '',
};

const INPUT_CLASS =
  'rounded-md border border-border bg-background px-2 py-1.5 text-sm text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';
const PRIMARY_BUTTON_CLASS =
  'rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';
const SECONDARY_BUTTON_CLASS =
  'rounded-md border border-border px-3 py-1.5 text-sm hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';

export function AuditFilters({ onApply, onClear }: AuditFiltersProps) {
  const [draft, setDraft] = useState<DraftFilters>(EMPTY_DRAFT);

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    onApply({
      actor: draft.actor.trim(),
      action: draft.action.trim(),
      outcome: draft.outcome,
      createdFrom: toUtcIso(draft.createdFrom),
      createdTo: toUtcIso(draft.createdTo),
    });
  }

  function handleClear() {
    setDraft(EMPTY_DRAFT);
    onClear();
  }

  return (
    <form
      data-testid="audit-filters-form"
      onSubmit={handleSubmit}
      className="flex flex-wrap items-end gap-3 rounded-lg border border-border bg-card px-3 py-2"
    >
      <label className="flex flex-col gap-1 text-xs">
        <span className="font-medium text-foreground">Actor</span>
        <input
          data-testid="audit-filter-actor"
          value={draft.actor}
          autoComplete="off"
          onChange={(event) => setDraft((prev) => ({ ...prev, actor: event.target.value }))}
          className={INPUT_CLASS}
        />
      </label>
      <label className="flex flex-col gap-1 text-xs">
        <span className="font-medium text-foreground">Action</span>
        <input
          data-testid="audit-filter-action"
          value={draft.action}
          autoComplete="off"
          onChange={(event) => setDraft((prev) => ({ ...prev, action: event.target.value }))}
          className={INPUT_CLASS}
        />
      </label>
      <label className="flex flex-col gap-1 text-xs">
        <span className="font-medium text-foreground">Outcome</span>
        <select
          data-testid="audit-filter-outcome"
          value={draft.outcome}
          onChange={(event) =>
            setDraft((prev) => ({ ...prev, outcome: event.target.value as AuditOutcome | '' }))
          }
          className={INPUT_CLASS}
        >
          <option value="">Any</option>
          <option value="success">success</option>
          <option value="denied">denied</option>
          <option value="failed">failed</option>
        </select>
      </label>
      <label className="flex flex-col gap-1 text-xs">
        <span className="font-medium text-foreground">Created from</span>
        <input
          type="datetime-local"
          data-testid="audit-filter-created-from"
          value={draft.createdFrom}
          onChange={(event) => setDraft((prev) => ({ ...prev, createdFrom: event.target.value }))}
          className={INPUT_CLASS}
        />
      </label>
      <label className="flex flex-col gap-1 text-xs">
        <span className="font-medium text-foreground">Created to</span>
        <input
          type="datetime-local"
          data-testid="audit-filter-created-to"
          value={draft.createdTo}
          onChange={(event) => setDraft((prev) => ({ ...prev, createdTo: event.target.value }))}
          className={INPUT_CLASS}
        />
      </label>
      <div className="flex items-center gap-2">
        <button type="submit" data-testid="audit-filters-apply" className={PRIMARY_BUTTON_CLASS}>
          Apply
        </button>
        <button
          type="button"
          data-testid="audit-filters-clear"
          onClick={handleClear}
          className={SECONDARY_BUTTON_CLASS}
        >
          Clear
        </button>
      </div>
    </form>
  );
}
