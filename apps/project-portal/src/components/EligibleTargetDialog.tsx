/**
 * EligibleTargetDialog — searchable target picker for project assign, project
 * transfer, group assign and task transfer.
 *
 * The list is a server-mode `SearchablePicker` (`multiple={false}`): the
 * returned eligible `AssignmentTargetEntry` entries are the only options, the
 * search input is search-only and never becomes a selection, and the chosen
 * entry's id is emitted as `targetOwner` (person) or `targetGroupId` (group).
 * No field accepts a typed user or group identifier. A platform admin's
 * project assignment additionally gets the `kind=group` tab. Loading, empty,
 * error and retry come from the picker's props; a refusal renders through
 * `RefusalNotice` and keeps the dialog open.
 */
import { useMemo, useState, type ReactNode } from 'react';
import { Modal, SearchablePicker, type SearchablePickerOption } from '@galaxy/ui-kit';
import type { components } from '@galaxy/api-clients/generated/project-management';
import { RefusalNotice } from './RefusalNotice';

type AssignmentTargetEntry = components['schemas']['AssignmentTargetEntry'];

export type EligibleTargetKind = 'person' | 'group';

export interface EligibleTargetDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  description?: ReactNode;
  confirmLabel: string;
  /** Prefix for every `data-testid` in the dialog. */
  testIdPrefix: string;
  /** Offers the `kind=group` tab; pass only for a platform admin on a project. */
  allowGroupTarget?: boolean;
  /** Eligible entries from `GET /assignmentTarget` for the current search. */
  entries: AssignmentTargetEntry[];
  /** Called with the search text typed by the user (server-mode search). */
  onSearchChange: (kind: EligibleTargetKind, search: string) => void;
  isLoading?: boolean;
  error?: Error | { message?: string } | null;
  onRetry?: () => void;
  /** Called with the selected target: `targetOwner` for a person, `targetGroupId` for a group. */
  onSubmit: (target: { targetOwner: string } | { targetGroupId: string }) => Promise<void>;
}

export function EligibleTargetDialog({
  open,
  onOpenChange,
  title,
  description,
  confirmLabel,
  testIdPrefix,
  allowGroupTarget = false,
  entries,
  onSearchChange,
  isLoading = false,
  error = null,
  onRetry,
  onSubmit,
}: EligibleTargetDialogProps) {
  const [kind, setKind] = useState<EligibleTargetKind>('person');
  const [searchText, setSearchText] = useState('');
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [refusal, setRefusal] = useState<unknown>(null);

  const options = useMemo<SearchablePickerOption[]>(() => {
    const active = entries.filter((entry) => entry.kind === kind);
    if (kind === 'group') {
      return active.map((entry) => ({ id: entry.id, label: entry.displayName }));
    }
    return active.map((entry) => {
      const groupNames = (entry.userGroups ?? []).map((group) => group.name).join(', ');
      return groupNames
        ? { id: entry.id, label: entry.displayName, description: groupNames }
        : { id: entry.id, label: entry.displayName };
    });
  }, [entries, kind]);

  function handleOpenChange(next: boolean) {
    if (!next) {
      setKind('person');
      setSearchText('');
      setSelectedId(null);
      setRefusal(null);
    }
    onOpenChange(next);
  }

  function selectKind(next: EligibleTargetKind) {
    if (next === kind) return;
    setKind(next);
    setSelectedId(null);
    setRefusal(null);
    onSearchChange(next, searchText);
  }

  function handleSearchChange(next: string) {
    setSearchText(next);
    // The search text is never a selection; typing clears any previous pick.
    setSelectedId(null);
    onSearchChange(kind, next);
  }

  function handleSelection(ids: string[]) {
    setSelectedId(ids[0] ?? null);
    setRefusal(null);
  }

  async function submit() {
    if (!selectedId || busy) return;
    setBusy(true);
    setRefusal(null);
    try {
      await onSubmit(kind === 'group' ? { targetGroupId: selectedId } : { targetOwner: selectedId });
      handleOpenChange(false);
    } catch (err) {
      setRefusal(err);
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal
      open={open}
      onOpenChange={handleOpenChange}
      title={title}
      description={description}
      testId={`${testIdPrefix}-dialog`}
      footer={
        <>
          <button
            type="button"
            data-testid={`${testIdPrefix}-cancel`}
            onClick={() => handleOpenChange(false)}
            className="rounded-md border border-border px-3 py-1.5 text-sm hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
          >
            Cancel
          </button>
          <button
            type="button"
            data-testid={`${testIdPrefix}-confirm`}
            disabled={!selectedId || busy}
            onClick={submit}
            className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
          >
            {busy ? 'Working…' : confirmLabel}
          </button>
        </>
      }
    >
      {allowGroupTarget ? (
        <div role="group" aria-label="Target kind" className="mb-3 flex gap-2">
          <button
            type="button"
            data-testid={`${testIdPrefix}-tab-person`}
            aria-pressed={kind === 'person'}
            onClick={() => selectKind('person')}
            className={`rounded-md border border-border px-3 py-1.5 text-sm focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary ${
              kind === 'person' ? 'bg-muted font-medium text-foreground' : 'text-muted-foreground hover:bg-muted'
            }`}
          >
            Person
          </button>
          <button
            type="button"
            data-testid={`${testIdPrefix}-tab-group`}
            aria-pressed={kind === 'group'}
            onClick={() => selectKind('group')}
            className={`rounded-md border border-border px-3 py-1.5 text-sm focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary ${
              kind === 'group' ? 'bg-muted font-medium text-foreground' : 'text-muted-foreground hover:bg-muted'
            }`}
          >
            User group
          </button>
        </div>
      ) : null}
      <SearchablePicker
        label={kind === 'group' ? 'User group' : 'Eligible person'}
        options={options}
        selected={selectedId ? [selectedId] : []}
        onChange={handleSelection}
        multiple={false}
        searchQuery={searchText}
        onSearchChange={handleSearchChange}
        isLoading={isLoading}
        error={error}
        onRetry={onRetry}
        emptyMessage="No eligible targets match."
        testId={`${testIdPrefix}-picker`}
      />
      {refusal ? (
        <div className="mt-3">
          <RefusalNotice error={refusal} />
        </div>
      ) : null}
    </Modal>
  );
}
