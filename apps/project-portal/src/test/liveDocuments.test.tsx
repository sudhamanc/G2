/**
 * Task 6.6 — AppSync live bridge for the four document/note events on the
 * existing `/projects/{projectId}` channel: `DocumentCreateEvent` appends
 * to the documents list (the server serves it oldest-first), `DocumentVersionCreateEvent` bumps the version
 * badge + invalidates the versions query, `NoteCreateEvent`/`NoteDeleteEvent`
 * patch the matching notes panel by target — cache patches land WITHOUT a
 * reload. The ≥30 s refetch fallback stays and the stale banner
 * (`live-stale-banner`) shows on disconnect.
 */
import { describe, expect, it } from 'vitest';
import { QueryClient } from '@tanstack/react-query';
import { screen, waitFor } from '@testing-library/react';
import { renderRoute, fakePmClient, fakeTransport, documentFixture, noteFixture, projectFixture } from '@/test/helpers';
import {
  applyEventToCache,
  patchEventCache,
  queryKeysForEvent,
  EVENT_TYPES,
  FALLBACK_POLL_MS,
} from '@/lib/events/invalidation';
import type { components } from '@galaxy/api-clients/generated/project-management';

type Document = components['schemas']['Document'];

const DOC_A = documentFixture({ id: 'doc-a', name: 'SOW-2027', documentType: 'sow', version: 1 });
const DOC_B = documentFixture({ id: 'doc-b', name: 'Permit-1', documentType: 'permit', version: 1 });

describe('live bridge — cache patches (task 6.6)', () => {
  it('DocumentCreateEvent appends to the documents list in server order (oldest-first) without a reload', () => {
    const queryClient = new QueryClient();
    queryClient.setQueryData(['documents', 'proj-1', ''], [DOC_A]);
    patchEventCache(
      { type: EVENT_TYPES.documentCreate, subject: DOC_B.id, data: { document: DOC_B } },
      queryClient,
    );
    // The server serves the list created_at ascending, so the newest document
    // lands at the end — not prepended (RC-PD-6).
    expect(queryClient.getQueryData(['documents', 'proj-1', ''])).toEqual([DOC_A, DOC_B]);
  });

  it('DocumentCreateEvent does not append into a type-filtered list of another type', () => {
    const queryClient = new QueryClient();
    queryClient.setQueryData(['documents', 'proj-1', 'permit'], [DOC_B]);
    patchEventCache(
      { type: EVENT_TYPES.documentCreate, subject: DOC_A.id, data: { document: DOC_A } },
      queryClient,
    );
    expect(queryClient.getQueryData(['documents', 'proj-1', 'permit'])).toEqual([DOC_B]);
  });

  it('DocumentVersionCreateEvent bumps the version badge and invalidates the versions query', () => {
    const queryClient = new QueryClient();
    queryClient.setQueryData(['documents', 'proj-1', ''], [DOC_A]);
    applyEventToCache(
      {
        type: EVENT_TYPES.documentVersionCreate,
        subject: DOC_A.id,
        data: { document: { id: DOC_A.id, version: 2, documentType: 'sow', customerProjectId: 'proj-1' } },
      },
      queryClient,
      { userId: 'pm-1' },
    );
    const list = queryClient.getQueryData(['documents', 'proj-1', '']) as Document[];
    expect(list[0]?.version).toBe(2);
    // The versions query + the computed status invalidate alongside.
    const keys = queryKeysForEvent(
      { type: EVENT_TYPES.documentVersionCreate, subject: DOC_A.id, data: { document: { id: DOC_A.id, customerProjectId: 'proj-1' } } },
      { userId: 'pm-1' },
    );
    expect(keys).toContainEqual(['documentVersions', DOC_A.id]);
    expect(keys).toContainEqual(['docRequirementStatus', 'proj-1']);
  });

  it('NoteCreateEvent prepends to the matching notes panel by target', () => {
    const queryClient = new QueryClient();
    const existing = noteFixture({ id: 'note-old' });
    queryClient.setQueryData(['notes', 'proj-1', 'site-a', ''], [existing]);
    const note = noteFixture({ id: 'note-new', siteId: 'site-a' });
    patchEventCache({ type: EVENT_TYPES.noteCreate, subject: note.id, data: { note } }, queryClient);
    expect(queryClient.getQueryData(['notes', 'proj-1', 'site-a', ''])).toEqual([note, existing]);
  });

  it('NoteDeleteEvent removes the note from the panels', () => {
    const queryClient = new QueryClient();
    const n1 = noteFixture({ id: 'note-1' });
    const n2 = noteFixture({ id: 'note-2' });
    queryClient.setQueryData(['notes', 'proj-1', '', ''], [n1, n2]);
    patchEventCache({ type: EVENT_TYPES.noteDelete, subject: n1.id, data: { note: { id: n1.id } } }, queryClient);
    expect(queryClient.getQueryData(['notes', 'proj-1', '', ''])).toEqual([n2]);
  });

  it('the fallback poll is never faster than 30 s', () => {
    expect(FALLBACK_POLL_MS).toBeGreaterThanOrEqual(30_000);
  });
});

describe('live bridge — end-to-end through the transport double', () => {
  it('a DocumentCreateEvent lands in the open documents list without a reload', async () => {
    const transport = fakeTransport();
    const pm = fakePmClient({
      GET: async (path) => {
        if (path.endsWith('/documentType')) return { data: [{ documentType: 'sow', custom: false }] };
        if (path.endsWith('/documentUploadPolicy')) return { data: { maxFileSizeBytes: 26214400, allowedMimeTypes: ['application/pdf'] } };
        if (path.endsWith('/documentRequirementStatus')) {
          return { data: { customerProjectId: 'proj-1', satisfied: true, checkedAt: '2026-12-19T10:00:00Z', items: [] } };
        }
        if (/\/document$/.test(path)) return { data: [DOC_A] };
        return { data: [] };
      },
    });
    await renderRoute('/projects/proj-1/documents', { pm, transport });
    await screen.findByTestId('document-row-doc-a');
    expect(screen.queryByTestId('document-row-doc-b')).not.toBeInTheDocument();

    // Seed the event through the bridge double (the AppSync channel).
    transport.emit({ type: EVENT_TYPES.documentCreate, subject: DOC_B.id, data: { document: DOC_B } });

    // The row appears from the cache patch — no refetch, no reload.
    await waitFor(() => expect(screen.getByTestId('document-row-doc-b')).toBeInTheDocument());
    expect(screen.getByTestId('document-row-doc-a')).toBeInTheDocument();
  });

  it('a NoteCreateEvent lands in the open project notes panel', async () => {
    const transport = fakeTransport();
    const pm = fakePmClient({
      GET: async (path) => {
        if (path.includes('/customerProject/')) return { data: projectFixture({ id: 'proj-1', ownerUserId: 'pm-1' }) };
        if (path.endsWith('/note')) return { data: [] };
        return { data: [] };
      },
    });
    await renderRoute('/projects/proj-1', { pm, transport });
    await screen.findByTestId('notes-panel-project');
    expect(screen.queryByTestId('note-row-note-live')).not.toBeInTheDocument();

    const note = noteFixture({ id: 'note-live', text: 'permit inspection moved to Tuesday' });
    transport.emit({ type: EVENT_TYPES.noteCreate, subject: note.id, data: { note } });

    await waitFor(() => expect(screen.getByTestId('note-row-note-live')).toBeInTheDocument());
    expect(screen.getByTestId('note-text-note-live')).toHaveTextContent('permit inspection moved to Tuesday');
  });

  it('a NoteDeleteEvent removes the note from the open panel', async () => {
    const transport = fakeTransport();
    const note = noteFixture({ id: 'note-gone' });
    const pm = fakePmClient({
      GET: async (path) => {
        if (path.includes('/customerProject/')) return { data: projectFixture({ id: 'proj-1', ownerUserId: 'pm-1' }) };
        if (path.endsWith('/note')) return { data: [note] };
        return { data: [] };
      },
    });
    await renderRoute('/projects/proj-1', { pm, transport });
    expect(await screen.findByTestId('note-row-note-gone')).toBeInTheDocument();

    transport.emit({ type: EVENT_TYPES.noteDelete, subject: note.id, data: { note: { id: note.id } } });

    await waitFor(() => expect(screen.queryByTestId('note-row-note-gone')).not.toBeInTheDocument());
  });

  it('shows the stale banner on disconnect', async () => {
    // No endpoint → the session never connects → the stale banner renders.
    await renderRoute('/projects/proj-1/documents', { pm: fakePmClient({}), endpoint: null });
    expect(await screen.findByTestId('live-stale-banner')).toBeInTheDocument();
  });
});
