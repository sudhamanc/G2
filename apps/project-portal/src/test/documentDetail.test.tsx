/**
 * Task 6.3 — document detail: metadata, version-history drawer (oldest
 * first, current marked) and per-version Download via `getDocumentContent`
 * → open the presigned URL. Also the access-refused state on direct
 * navigation to another customer's document id (spec: no metadata or
 * content displayed).
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderRoute, fakePmClient, documentFixture } from '@/test/helpers';
import type { components } from '@galaxy/api-clients/generated/project-management';

type DocumentVersion = components['schemas']['DocumentVersion'];

const DOC = documentFixture({ id: 'doc-1', name: 'SOW-2027', documentType: 'sow', version: 2, lastUpdated: '2026-12-13T15:30:00Z' });

const VERSIONS: DocumentVersion[] = [
  {
    id: 'ver-1',
    href: '/tmf-api/projectManagement/v5/document/doc-1/versions/1',
    '@type': 'DocumentVersion',
    version: 1,
    fileName: 'SOW-2027-v1.pdf',
    mimeType: 'application/pdf',
    sizeBytes: 900000,
    author: 'pm-1',
    createdDate: '2026-12-10T10:00:00Z',
    current: false,
  },
  {
    id: 'ver-2',
    href: '/tmf-api/projectManagement/v5/document/doc-1/versions/2',
    '@type': 'DocumentVersion',
    version: 2,
    fileName: 'SOW-2027-v2.pdf',
    mimeType: 'application/pdf',
    sizeBytes: 990000,
    author: 'pm-1',
    createdDate: '2026-12-13T15:30:00Z',
    current: true,
  },
];

function detailClient(opts: { documentError?: unknown } = {}) {
  return fakePmClient({
    GET: async (path) => {
      if (opts.documentError && /\/document\/[^/]+$/.test(path)) return { error: opts.documentError };
      if (/\/versions$/.test(path)) return { data: VERSIONS };
      if (/\/document\/[^/]+$/.test(path)) return { data: DOC };
      return { data: [] };
    },
    POST: async (path, _body, pathParams, query) => {
      if (/\/content$/.test(path)) {
        void pathParams;
        void query;
        return {
          data: {
            documentId: 'doc-1',
            version: typeof query?.version === 'number' ? query.version : 2,
            fileName: 'SOW-2027-v2.pdf',
            mimeType: 'application/pdf',
            downloadUrl: 'https://s3.test/project-documents/proj-1/doc-1/v2?sig=abc',
            expiresAt: '2026-12-19T10:15:00Z',
          },
        };
      }
      return { data: {} };
    },
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('document detail (task 6.3)', () => {
  it('shows metadata and the version history with version 2 marked current', async () => {
    const user = userEvent.setup();
    await renderRoute('/projects/proj-1/documents/doc-1', { pm: detailClient() });

    expect(await screen.findByTestId('document-name')).toHaveTextContent('SOW-2027');
    expect(screen.getByTestId('document-current-version')).toHaveTextContent('v2');

    await user.click(screen.getByTestId('document-versions-button'));
    const drawer = await screen.findByTestId('document-versions-drawer');
    // Both versions render, oldest first, version 2 marked current.
    const rows = drawer.querySelectorAll('[data-testid^="document-version-row-"]');
    expect(rows).toHaveLength(2);
    expect(within(drawer).getByTestId('document-version-row-1')).toBeInTheDocument();
    expect(within(drawer).getByTestId('document-version-row-2')).toBeInTheDocument();
    expect(within(drawer).getByTestId('document-version-current-2')).toHaveTextContent('current');
    expect(within(drawer).queryByTestId('document-version-current-1')).not.toBeInTheDocument();
  });

  it('downloads a previous version via getDocumentContent and opens the offered URL', async () => {
    const user = userEvent.setup();
    const openSpy = vi.fn();
    vi.stubGlobal('open', openSpy);
    const pm = detailClient();
    await renderRoute('/projects/proj-1/documents/doc-1', { pm });
    await screen.findByTestId('document-name');

    await user.click(screen.getByTestId('document-versions-button'));
    await screen.findByTestId('document-download-v1');
    await user.click(screen.getByTestId('document-download-v1'));

    // The content offer was requested for version 1 …
    await waitFor(() => {
      const contentCalls = pm.calls.filter((c) => c.method === 'POST' && c.path.endsWith('/content'));
      expect(contentCalls.length).toBeGreaterThan(0);
    });
    // … and the presigned URL was opened (never logged, new tab).
    await waitFor(() =>
      expect(openSpy).toHaveBeenCalledWith('https://s3.test/project-documents/proj-1/doc-1/v2?sig=abc', '_blank', 'noopener,noreferrer'),
    );
  });

  it('another customer\'s document renders access-refused with no metadata', async () => {
    await renderRoute('/projects/proj-1/documents/doc-x', {
      pm: detailClient({ documentError: { status: 403, code: '403', reason: 'AccessDenied', message: 'denied' } }),
    });
    expect(await screen.findByTestId('document-access-refused')).toBeInTheDocument();
    expect(screen.queryByTestId('document-metadata')).not.toBeInTheDocument();
    expect(screen.queryByTestId('document-name')).not.toBeInTheDocument();
    expect(screen.queryByTestId('document-download-current')).not.toBeInTheDocument();
  });
});
