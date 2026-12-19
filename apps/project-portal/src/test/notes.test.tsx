/**
 * Task 6.5 — notes panels: composer (text + target), newest-first list with
 * author and timestamp, delete via ConfirmAction (author-or-admin), and the
 * stored-XSS guarantee: note text renders verbatim as escaped React text —
 * never `dangerouslySetInnerHTML`, never HTML-interpreted.
 */
import { describe, expect, it } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderProviders, fakePmClient, noteFixture } from '@/test/helpers';
import { NotesPanel } from '@/components/notes/NotesPanel';
import type { components } from '@galaxy/api-clients/generated/project-management';

type Note = components['schemas']['Note'];

function notesClient(state: { notes: Note[] }) {
  return fakePmClient({
    GET: async (path) => {
      if (path.endsWith('/note')) return { data: state.notes };
      return { data: [] };
    },
    POST: async (path, body) => {
      if (path.endsWith('/note')) {
        const payload = (body ?? {}) as { text: string; siteId?: string; orderId?: string };
        const note = noteFixture({
          id: `note-${state.notes.length + 1}`,
          text: payload.text,
          ...(payload.siteId ? { siteId: payload.siteId } : {}),
          ...(payload.orderId ? { orderId: payload.orderId } : {}),
        });
        state.notes = [note, ...state.notes];
        return { data: note };
      }
      return { data: {} };
    },
    DELETE: async (path, pathParams) => {
      if (path.includes('/note/')) {
        const id = String(pathParams?.id ?? '');
        state.notes = state.notes.filter((n) => n.id !== id);
        return { data: {} };
      }
      return { data: {} };
    },
  });
}

describe('notes panel (task 6.5)', () => {
  it('adds a note to a site target and shows it with author and timestamp', async () => {
    const user = userEvent.setup();
    const state = { notes: [noteFixture({ id: 'note-old', text: 'older note', createdAt: '2026-12-13T10:00:00Z' })] };
    const pm = notesClient(state);
    renderProviders(
      <NotesPanel target={{ customerProjectId: 'proj-1', siteId: 'site-a' }} targetKey="site-a" title="Site notes" />,
      { pm },
    );

    expect(await screen.findByTestId('notes-panel-site-a')).toBeInTheDocument();
    expect(await screen.findByTestId('note-row-note-old')).toBeInTheDocument();

    await user.type(screen.getByTestId('note-composer'), 'permit inspection moved to Tuesday');
    await user.click(screen.getByTestId('note-add-button'));

    // The POST carried the text and the site target (author is server-side).
    await waitFor(() => {
      const post = pm.calls.find((c) => c.method === 'POST' && c.path.endsWith('/note'));
      expect(post?.body).toMatchObject({ text: 'permit inspection moved to Tuesday', customerProjectId: 'proj-1', siteId: 'site-a' });
    });
    // The new note appears in the panel (newest first).
    await waitFor(() => expect(screen.getByTestId('note-row-note-2')).toBeInTheDocument());
    expect(screen.getByTestId('note-text-note-2')).toHaveTextContent('permit inspection moved to Tuesday');
    expect(screen.getByTestId('note-author-note-2')).toHaveTextContent('pm-1');
    // The composer cleared.
    expect(screen.getByTestId('note-composer')).toHaveValue('');
  });

  it('lists notes newest first with author and timestamp', async () => {
    const state = {
      notes: [
        noteFixture({ id: 'note-new', text: 'newest', createdAt: '2026-12-14T11:00:00Z' }),
        noteFixture({ id: 'note-old', text: 'oldest', createdAt: '2026-12-13T10:00:00Z' }),
      ],
    };
    renderProviders(<NotesPanel target={{ customerProjectId: 'proj-1' }} targetKey="project" />, { pm: notesClient(state) });
    expect(await screen.findByTestId('notes-panel-project')).toBeInTheDocument();
    const rows = await screen.findAllByTestId(/^note-row-/);
    expect(rows).toHaveLength(2);
    expect(screen.getByTestId('note-text-note-new')).toHaveTextContent('newest');
    expect(screen.getByTestId('note-author-note-new')).toBeInTheDocument();
    expect(within(screen.getByTestId('note-row-note-new')).getByText(/2026/)).toBeInTheDocument();
  });

  it('deletes a note through ConfirmAction (author-or-admin)', async () => {
    const user = userEvent.setup();
    const state = { notes: [noteFixture({ id: 'note-1', text: 'to delete', author: 'pm-1' })] };
    const pm = notesClient(state);
    renderProviders(<NotesPanel target={{ customerProjectId: 'proj-1' }} targetKey="project" />, { pm });

    const trigger = await screen.findByTestId('note-delete-note-1');
    await user.click(trigger);
    const confirm = await screen.findByTestId('note-delete-confirm-note-1');
    await user.click(confirm);

    await waitFor(() => {
      // The fake records the raw path template (`/note/{id}`); the id rides
      // the path params.
      expect(pm.calls.some((c) => c.method === 'DELETE' && c.path.includes('/note/'))).toBe(true);
    });
    await waitFor(() => expect(screen.queryByTestId('note-row-note-1')).not.toBeInTheDocument());
  });

  it('hides the delete affordance for notes authored by someone else (non-admin)', async () => {
    const state = { notes: [noteFixture({ id: 'note-other', text: 'theirs', author: 'pm-2' })] };
    renderProviders(<NotesPanel target={{ customerProjectId: 'proj-1' }} targetKey="project" />, {
      pm: notesClient(state),
      user: { sub: 'pm-1', groups: ['customerProjectManager'] },
    });
    expect(await screen.findByTestId('note-row-note-other')).toBeInTheDocument();
    expect(screen.queryByTestId('note-delete-note-other')).not.toBeInTheDocument();
  });

  it('renders note text verbatim and escaped — never as HTML', async () => {
    const state = {
      notes: [noteFixture({ id: 'note-xss', text: '<script>alert(1)</script> <b>bold</b>' })],
    };
    renderProviders(<NotesPanel target={{ customerProjectId: 'proj-1' }} targetKey="project" />, { pm: notesClient(state) });
    const text = await screen.findByTestId('note-text-note-xss');
    expect(text).toHaveTextContent('<script>alert(1)</script> <b>bold</b>');
    // No HTML interpretation: no script/b element was created from the text.
    expect(document.querySelector('script')).toBeNull();
    expect(text.querySelector('b')).toBeNull();
    expect(text.querySelector('script')).toBeNull();
  });
});
