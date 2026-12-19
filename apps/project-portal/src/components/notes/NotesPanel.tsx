/**
 * NotesPanel — generic notes panel for a project, one of its sites or one of
 * its orders (task 6.5; spec: "Notes are addable and visible per project,
 * site and order"). Mount it with the target triple:
 *
 *   <NotesPanel target={{ customerProjectId, siteId? , orderId? }} targetKey="project" />
 *
 * Composer (text + target) → `POST /note` (author = the authenticated
 * caller, never client input); newest-first list with author and timestamp;
 * delete via `ConfirmAction` (author-or-unrestricted-admin — the UI shows
 * the affordance, the API enforces).
 *
 * Stored-XSS (design › Security): note text is stored verbatim and ALWAYS
 * rendered escaped — as React text nodes, never `dangerouslySetInnerHTML`,
 * never HTML-interpreted.
 */
import { useState } from 'react';
import { ConfirmAction, EmptyState, ErrorState, Skeleton } from '@galaxy/ui-kit';
import { useAuth } from '@/lib/auth/AuthProvider';
import { useCapabilities } from '@/hooks/useCapabilities';
import { useCreateNote, useDeleteNote, useNotes, type Note, type NoteTarget } from '@/hooks/documents';
import { ROLES } from '@/lib/roles';
import { readOnlyHidden } from '@/lib/readOnlyHidden';

const NOTE_MAX_CHARS = 4000;

function formatTimestamp(value?: string | null): string {
  if (!value) return '—';
  try {
    return new Date(value).toLocaleString();
  } catch {
    return value;
  }
}

export interface NotesPanelProps {
  target: NoteTarget;
  /** Stable target key for the test hook: `notes-panel-<targetKey>`. */
  targetKey: string;
  /** Panel heading (e.g. "Project notes", "Site notes"). */
  title?: string;
}

export function NotesPanel({ target, targetKey, title }: NotesPanelProps) {
  const { user } = useAuth();
  const { can } = useCapabilities();
  const notes = useNotes(target);
  const createNote = useCreateNote(target);
  const deleteNote = useDeleteNote(target);
  const [text, setText] = useState('');

  const isAdmin = (user?.groups ?? []).includes(ROLES.admin);

  async function handleAdd() {
    const trimmed = text.trim();
    if (!trimmed) return;
    await createNote.mutateAsync(trimmed);
    setText('');
  }

  function canDelete(note: Note): boolean {
    // Author-or-unrestricted-admin (the API enforces after the Cedar
    // decision); the UI hides the affordance for everyone else.
    return can(readOnlyHidden.noteDelete) && (isAdmin || note.author === user?.sub);
  }

  const error = createNote.error ?? deleteNote.error ?? notes.error;

  return (
    <section
      aria-labelledby={`notes-heading-${targetKey}`}
      data-testid={`notes-panel-${targetKey}`}
      className="flex flex-col gap-3 rounded-lg border border-border bg-card px-4 py-3"
    >
      <h3 id={`notes-heading-${targetKey}`} className="text-sm font-semibold text-foreground">
        {title ?? 'Notes'}
      </h3>

      {can(readOnlyHidden.noteCreate) ? (
        <div className="flex flex-col gap-2">
          <label className="sr-only" htmlFor={`note-composer-${targetKey}`}>
            Note text
          </label>
          <textarea
            id={`note-composer-${targetKey}`}
            data-testid="note-composer"
            value={text}
            onChange={(e) => setText(e.target.value)}
            maxLength={NOTE_MAX_CHARS}
            rows={2}
            placeholder="Add a note… (plain text, stored verbatim)"
            className="w-full rounded-md border border-border bg-background px-2 py-1.5 text-sm"
          />
          <div className="flex items-center gap-2">
            <button
              type="button"
              data-testid="note-add-button"
              disabled={text.trim().length === 0 || createNote.isPending}
              onClick={() => void handleAdd()}
              className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
            >
              {createNote.isPending ? 'Adding…' : 'Add note'}
            </button>
            <span className="text-xs text-muted-foreground">{text.length}/{NOTE_MAX_CHARS}</span>
          </div>
        </div>
      ) : null}

      {error ? (
        <p role="alert" data-testid={`notes-error-${targetKey}`} className="text-sm text-danger">
          {error instanceof Error ? error.message : 'Notes request failed'}
        </p>
      ) : null}

      {notes.isLoading ? (
        <div role="status" aria-label="Loading notes" className="flex flex-col gap-2">
          <Skeleton className="h-10 w-full" />
          <Skeleton className="h-10 w-2/3" />
        </div>
      ) : notes.error ? (
        <ErrorState error={notes.error} onRetry={notes.refetch} title="Notes unavailable" testId={`notes-state-error-${targetKey}`} />
      ) : (notes.data ?? []).length === 0 ? (
        <EmptyState title="No notes yet" description="Notes added here appear for everyone with access, live." testId={`notes-empty-${targetKey}`} />
      ) : (
        <ul className="flex flex-col gap-2">
          {(notes.data ?? []).map((note) => (
            <li
              key={note.id}
              data-testid={`note-row-${note.id}`}
              className="flex items-start justify-between gap-3 rounded-md border border-border bg-background px-3 py-2 text-sm"
            >
              <div className="min-w-0">
                {/* Escaped by construction: React text node, never HTML. */}
                <p className="whitespace-pre-wrap break-words text-foreground" data-testid={`note-text-${note.id}`}>
                  {note.text}
                </p>
                <p className="mt-1 text-xs text-muted-foreground">
                  <span data-testid={`note-author-${note.id}`}>{note.author}</span> ·{' '}
                  <time dateTime={note.createdAt}>{formatTimestamp(note.createdAt)}</time>
                </p>
              </div>
              {canDelete(note) ? (
                <ConfirmAction
                  label="Delete"
                  title="Delete this note?"
                  description="The note is removed for everyone. Only the author or an unrestricted administrator may delete it."
                  confirmLabel="Delete note"
                  destructive
                  triggerTestId={`note-delete-${note.id}`}
                  dialogTestId={`note-delete-dialog-${note.id}`}
                  confirmTestId={`note-delete-confirm-${note.id}`}
                  onConfirm={async () => {
                    await deleteNote.mutateAsync(note.id);
                  }}
                />
              ) : null}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}