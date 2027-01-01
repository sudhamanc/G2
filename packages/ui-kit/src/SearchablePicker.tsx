/**
 * SearchablePicker — accessible type-to-filter picker for the Users and
 * groups screen (design › UI › Components/files). The search `<input>` is
 * **search-only**: its text filters the options (client mode) or asks the
 * caller to search (server mode, when `onSearchChange` is supplied) and never
 * becomes a selection. A selection is always an option's `id`.
 */
import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from 'react';
import { ErrorState } from './ErrorState';
import { Skeleton } from './Skeleton';

export interface SearchablePickerOption {
  /** Identifier emitted by `onChange`; never typed by the user. */
  id: string;
  /** Human-readable name or email shown in the list and chips. */
  label: string;
  /** Optional secondary text matched by client-side search. */
  description?: string;
}

export interface SearchablePickerProps {
  /** Visible label; names the search input and the listbox. */
  label: string;
  /** Selectable entries. */
  options: SearchablePickerOption[];
  /** Ids of the currently selected options. */
  selected: string[];
  /** Called with the next ids whenever a selection changes. */
  onChange: (ids: string[]) => void;
  /** Allow more than one selection (default true). */
  multiple?: boolean;
  /** Controlled search text; omit to let the picker keep its own search text. */
  searchQuery?: string;
  /** Server mode: called with the raw search text; options are assumed filtered by the caller. */
  onSearchChange?: (query: string) => void;
  /** Shows loading skeletons instead of options. */
  isLoading?: boolean;
  /** Shows an error state with retry instead of options. */
  error?: Error | { message?: string } | null;
  /** Retry action for the error state. */
  onRetry?: () => void;
  /** Message shown when no option matches the search. */
  emptyMessage?: string;
  /** Stable test-id prefix (default `searchable-picker`). */
  testId?: string;
}

export function SearchablePicker({
  label,
  options,
  selected,
  onChange,
  multiple = true,
  searchQuery,
  onSearchChange,
  isLoading = false,
  error,
  onRetry,
  emptyMessage = 'No matching options.',
  testId = 'searchable-picker',
}: SearchablePickerProps) {
  const [internalQuery, setInternalQuery] = useState('');
  const [activeIndex, setActiveIndex] = useState(-1);
  const knownLabels = useRef(new Map<string, string>());

  // Remember labels of options seen so far: in server mode the options list
  // narrows with each search, and a selected chip must still name its entry.
  useEffect(() => {
    for (const option of options) knownLabels.current.set(option.id, option.label);
  }, [options]);

  const query = searchQuery !== undefined ? searchQuery : internalQuery;
  const isServerMode = onSearchChange !== undefined;

  const visibleOptions = useMemo(() => {
    if (isServerMode) return options;
    const needle = query.trim().toLowerCase();
    if (!needle) return options;
    return options.filter(
      (option) =>
        option.label.toLowerCase().includes(needle) ||
        (option.description ?? '').toLowerCase().includes(needle),
    );
  }, [isServerMode, options, query]);

  const activeOption =
    activeIndex >= 0 && activeIndex < visibleOptions.length ? visibleOptions[activeIndex] : undefined;

  const showListbox = !error && !isLoading && visibleOptions.length > 0;

  function handleQueryChange(next: string) {
    if (searchQuery === undefined) setInternalQuery(next);
    setActiveIndex(-1);
    onSearchChange?.(next);
  }

  function moveActive(direction: 1 | -1) {
    if (visibleOptions.length === 0) return;
    setActiveIndex((current) => {
      const normalized = current < 0 || current >= visibleOptions.length ? -1 : current;
      if (normalized < 0) return direction === 1 ? 0 : visibleOptions.length - 1;
      return Math.max(0, Math.min(normalized + direction, visibleOptions.length - 1));
    });
  }

  function handleKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      moveActive(1);
      return;
    }
    if (event.key === 'ArrowUp') {
      event.preventDefault();
      moveActive(-1);
      return;
    }
    if (event.key === 'Enter') {
      event.preventDefault();
      if (activeOption) toggleOption(activeOption.id);
    }
  }

  function toggleOption(id: string) {
    if (multiple) {
      const next = selected.includes(id) ? selected.filter((s) => s !== id) : [...selected, id];
      onChange(next);
    } else {
      const next = selected.includes(id) ? [] : [id];
      onChange(next);
    }
  }

  function removeSelected(id: string) {
    onChange(selected.filter((s) => s !== id));
  }

  function resolveLabel(id: string) {
    const option = options.find((o) => o.id === id);
    return option ? option.label : (knownLabels.current.get(id) ?? id);
  }

  return (
    <div data-testid={testId} className="flex flex-col gap-2">
      <label
        id={`${testId}-label`}
        htmlFor={`${testId}-search`}
        className="text-sm font-medium text-foreground"
      >
        {label}
      </label>
      <input
        id={`${testId}-search`}
        data-testid={`${testId}-search`}
        type="search"
        role="combobox"
        aria-expanded={showListbox}
        aria-controls={showListbox ? `${testId}-listbox` : undefined}
        aria-autocomplete="list"
        aria-activedescendant={activeOption ? `${testId}-option-${activeOption.id}` : undefined}
        aria-labelledby={`${testId}-label`}
        autoComplete="off"
        value={query}
        onChange={(event) => handleQueryChange(event.target.value)}
        onKeyDown={handleKeyDown}
        className="w-full rounded-md border border-border bg-background px-2 py-1.5 text-sm text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
      />
      {selected.length > 0 ? (
        <ul className="flex flex-wrap gap-1.5" aria-label={`${label} selected`}>
          {selected.map((id) => (
            <li
              key={id}
              data-testid={`${testId}-selected-${id}`}
              className="inline-flex items-center gap-1 rounded-full border border-border bg-muted px-2 py-0.5 text-xs text-foreground"
            >
              <span>{resolveLabel(id)}</span>
              <button
                type="button"
                data-testid={`${testId}-remove-${id}`}
                aria-label={`Remove ${resolveLabel(id)}`}
                onClick={() => removeSelected(id)}
                className="rounded-full px-1 text-muted-foreground hover:text-danger focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
              >
                ×
              </button>
            </li>
          ))}
        </ul>
      ) : null}
      {error ? (
        <ErrorState error={error} onRetry={onRetry} testId={`${testId}-error`} />
      ) : isLoading ? (
        <div data-testid={`${testId}-loading`} className="flex flex-col gap-1.5">
          <Skeleton className="h-8 w-full" />
          <Skeleton className="h-8 w-full" />
        </div>
      ) : visibleOptions.length > 0 ? (
        <ul
          id={`${testId}-listbox`}
          role="listbox"
          aria-labelledby={`${testId}-label`}
          aria-multiselectable={multiple}
          className="max-h-60 overflow-auto rounded-md border border-border bg-card p-1"
        >
          {visibleOptions.map((option) => {
            const isSelected = selected.includes(option.id);
            return (
              <li
                key={option.id}
                id={`${testId}-option-${option.id}`}
                data-testid={`${testId}-option-${option.id}`}
                role="option"
                aria-selected={isSelected}
                onClick={() => toggleOption(option.id)}
                className={`flex cursor-pointer flex-col rounded px-2 py-1.5 text-sm text-foreground hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary ${option.id === activeOption?.id ? 'bg-muted' : ''}`}
              >
                <span className={isSelected ? 'font-medium' : undefined}>{option.label}</span>
                {option.description ? (
                  <span className="text-xs text-muted-foreground">{option.description}</span>
                ) : null}
              </li>
            );
          })}
        </ul>
      ) : (
        <p data-testid={`${testId}-empty`} className="text-sm text-muted-foreground">
          {emptyMessage}
        </p>
      )}
    </div>
  );
}
