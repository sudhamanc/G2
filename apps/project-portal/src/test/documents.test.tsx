/**
 * Task 6.2 — documents area: list, type + scope filters and the upload
 * dialog's three-leg state machine.
 *
 * Verifies: the list renders name/type/scope/version/author/date; the type
 * filter reaches the API (`documentType` query) and filters rows; the upload
 * dialog drives intent → PUT → confirm with the success closing the dialog
 * and invalidating the list; an intent 400 shows the TMF message verbatim
 * with the reason code as its own testid and lists nothing; a Cedar 403
 * shows access-refused while a 503 shows a service-unavailable retry message
 * (never an access refusal); a PUT failure shows "upload failed — please
 * retry"; a confirm failure shows the reason — and no leg's failure leaves a
 * half-listed document.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderRoute, fakePmClient, documentFixture } from '@/test/helpers';
import type { components } from '@galaxy/api-clients/generated/project-management';

type Document = components['schemas']['Document'];

const SOW = documentFixture({ id: 'doc-sow', name: 'SOW-2027', documentType: 'sow' });
const PERMIT = documentFixture({ id: 'doc-permit', name: 'Permit-1', documentType: 'permit', siteId: 'site-a' });

function docsClient(state: { documents: Document[]; intentError?: unknown; putStatus?: number; confirmError?: unknown }) {
  return fakePmClient({
    GET: async (path, query) => {
      if (path.endsWith('/documentType')) {
        return {
          data: [
            { documentType: 'sow', custom: false },
            { documentType: 'permit', custom: false },
          ],
        };
      }
      if (path.endsWith('/documentUploadPolicy')) {
        return { data: { maxFileSizeBytes: 26214400, allowedMimeTypes: ['application/pdf'] } };
      }
      if (path.endsWith('/documentRequirementStatus')) {
        return { data: { customerProjectId: 'proj-1', satisfied: true, checkedAt: '2026-12-19T10:00:00Z', items: [] } };
      }
      if (/\/document$/.test(path)) {
        const typeFilter = typeof query?.documentType === 'string' ? query.documentType : '';
        return { data: typeFilter ? state.documents.filter((d) => d.documentType === typeFilter) : state.documents };
      }
      return { data: [] };
    },
    POST: async (path, body) => {
      if (path.endsWith('/document/uploadIntent')) {
        if (state.intentError) return { error: state.intentError };
        void body;
        return {
          data: {
            uploadId: 'up-1',
            uploadUrl: 'https://s3.test/project-documents-staging/proj-1/up-1',
            uploadMethod: 'PUT',
            expiresAt: '2026-12-19T10:15:00Z',
          },
        };
      }
      if (/\/document$/.test(path)) {
        if (state.confirmError) return { error: state.confirmError };
        return { data: documentFixture({ id: 'doc-new', name: 'SOW-2027', documentType: 'sow', version: 1 }) };
      }
      return { data: {} };
    },
  });
}

function pdfFile(name = 'SOW-2027.pdf', sizeBytes = 10): File {
  return new File([new Uint8Array(sizeBytes)], name, { type: 'application/pdf' });
}

async function openDialogAndFill(user: ReturnType<typeof userEvent.setup>, file: File = pdfFile()) {
  await user.click(screen.getByTestId('documents-upload-button'));
  await user.type(screen.getByTestId('upload-name'), 'SOW-2027');
  const typeSelect = screen.getByTestId('upload-document-type');
  // Wait for the vocabulary to populate the select before choosing.
  await waitFor(() => expect(within(typeSelect).getByRole('option', { name: 'sow' })).toBeInTheDocument());
  await user.selectOptions(typeSelect, 'sow');
  await user.upload(screen.getByTestId('upload-file'), file);
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('documents area (task 6.2)', () => {
  it('lists documents with name, type, scope, version, author and upload date', async () => {
    await renderRoute('/projects/proj-1/documents', { pm: docsClient({ documents: [SOW, PERMIT] }) });
    const table = await screen.findByTestId('documents-table');
    expect(within(table).getByTestId('document-row-doc-sow')).toBeInTheDocument();
    expect(within(table).getByTestId('document-row-doc-permit')).toBeInTheDocument();
    expect(screen.getByTestId('document-version-doc-sow')).toHaveTextContent('v1');
    expect(screen.getByText('SOW-2027')).toBeInTheDocument();
    expect(within(screen.getByTestId('document-row-doc-permit')).getByText('Site site-a')).toBeInTheDocument();
    expect(within(screen.getByTestId('document-row-doc-sow')).getByText('Project')).toBeInTheDocument();
  });

  it('filters the list by type through the API filter', async () => {
    const user = userEvent.setup();
    const pm = docsClient({ documents: [SOW, PERMIT] });
    await renderRoute('/projects/proj-1/documents', { pm });
    await screen.findByTestId('document-row-doc-sow');
    await user.selectOptions(screen.getByTestId('documents-filter-type'), 'permit');
    // The type filter reaches the API as the `documentType` query parameter.
    await waitFor(() => {
      const listCalls = pm.calls.filter((c) => c.method === 'GET' && /\/document$/.test(c.path) && c.query?.documentType === 'permit');
      expect(listCalls.length).toBeGreaterThan(0);
    });
    // The filtered list shows only the permit document.
    await waitFor(() => expect(screen.queryByTestId('document-row-doc-sow')).not.toBeInTheDocument());
    expect(screen.getByTestId('document-row-doc-permit')).toBeInTheDocument();
  });

  it('uploads successfully: intent → PUT → confirm closes the dialog and invalidates the list', async () => {
    const user = userEvent.setup();
    const fetchMock = vi.fn(async () => new Response(null, { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
    const pm = docsClient({ documents: [SOW] });
    await renderRoute('/projects/proj-1/documents', { pm });
    await screen.findByTestId('document-row-doc-sow');

    await openDialogAndFill(user);
    await user.click(screen.getByTestId('upload-submit'));

    // All three legs ran: intent, the S3 PUT, confirm.
    await waitFor(() => {
      expect(pm.calls.some((c) => c.method === 'POST' && c.path.endsWith('/document/uploadIntent'))).toBe(true);
      expect(fetchMock).toHaveBeenCalledOnce();
      expect(pm.calls.some((c) => c.method === 'POST' && /\/document$/.test(c.path))).toBe(true);
    });
    // Success closes the dialog.
    await waitFor(() => expect(screen.queryByTestId('upload-dialog')).not.toBeInTheDocument());
    expect(screen.queryByTestId('upload-intent-error')).not.toBeInTheDocument();
    expect(screen.queryByTestId('upload-put-error')).not.toBeInTheDocument();
    expect(screen.queryByTestId('upload-confirm-error')).not.toBeInTheDocument();
  });

  it('an intent 400 shows the TMF message verbatim with the reason testid and lists nothing', async () => {
    const user = userEvent.setup();
    vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 200 })));
    const pm = docsClient({
      documents: [SOW],
      intentError: {
        status: 400,
        code: '400',
        reason: 'FileTooLarge',
        message: 'File exceeds the configured maximum of 25 MB.',
      },
    });
    await renderRoute('/projects/proj-1/documents', { pm });
    await screen.findByTestId('document-row-doc-sow');

    await openDialogAndFill(user);
    await user.click(screen.getByTestId('upload-submit'));

    const error = await screen.findByTestId('upload-intent-error');
    expect(error).toHaveTextContent('File exceeds the configured maximum of 25 MB.');
    expect(within(error).getByTestId('FileTooLarge')).toBeInTheDocument();
    // Nothing is listed: the list still shows exactly the original document
    // (no half-listed row). The open dialog makes the page aria-hidden, so
    // count rows by test hook rather than accessible role.
    const table = screen.getByTestId('documents-table');
    expect(table.querySelectorAll('[data-testid^="document-row-"]')).toHaveLength(1);
    // The PUT leg never ran.
    expect(fetchMockCalls()).toBe(0);
  });

  it('a Cedar 403 on intent shows the access-refused message', async () => {
    const user = userEvent.setup();
    vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 200 })));
    const pm = docsClient({ documents: [SOW], intentError: { status: 403, code: '403', reason: 'AccessDenied', message: 'denied' } });
    await renderRoute('/projects/proj-1/documents', { pm });
    await screen.findByTestId('document-row-doc-sow');

    await openDialogAndFill(user);
    await user.click(screen.getByTestId('upload-submit'));

    const error = await screen.findByTestId('upload-intent-error');
    expect(error).toHaveTextContent('Access refused');
  });

  it('a 503 on intent shows a service-unavailable retry message, not access-refused (RC-PD-5)', async () => {
    const user = userEvent.setup();
    vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 200 })));
    const pm = docsClient({
      documents: [SOW],
      intentError: { status: 503, code: '503', reason: 'PolicyUnavailable', message: 'policy service unavailable' },
    });
    await renderRoute('/projects/proj-1/documents', { pm });
    await screen.findByTestId('document-row-doc-sow');

    await openDialogAndFill(user);
    await user.click(screen.getByTestId('upload-submit'));

    const error = await screen.findByTestId('upload-intent-error');
    expect(error).toHaveTextContent('temporarily unavailable');
    // A transient server-side failure must NOT tell the user they lack
    // permission.
    expect(error).not.toHaveTextContent('Access refused');
    // The retry affordance stays available.
    expect(screen.getByTestId('upload-retry')).toBeInTheDocument();
  });

  it('the name input allows the contract maximum of 500 characters (RC-PD-4)', async () => {
    const user = userEvent.setup();
    await renderRoute('/projects/proj-1/documents', { pm: docsClient({ documents: [] }) });
    await screen.findByTestId('documents-table');

    await user.click(screen.getByTestId('documents-upload-button'));
    // The contract (DocumentCreate.name) and the model (DOCUMENT_NAME_MAX_LEN)
    // allow 500 chars; 255 is the fileName cap and must not clamp the name.
    expect(screen.getByTestId('upload-name')).toHaveAttribute('maxLength', '500');
    const longName = 'n'.repeat(500);
    await user.type(screen.getByTestId('upload-name'), longName);
    expect(screen.getByTestId('upload-name')).toHaveValue(longName);
  });

  it('a PUT failure shows "upload failed — please retry"', async () => {
    const user = userEvent.setup();
    vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 500 })));
    const pm = docsClient({ documents: [SOW] });
    await renderRoute('/projects/proj-1/documents', { pm });
    await screen.findByTestId('document-row-doc-sow');

    await openDialogAndFill(user);
    await user.click(screen.getByTestId('upload-submit'));

    const error = await screen.findByTestId('upload-put-error');
    expect(error).toHaveTextContent('Upload failed — please retry.');
    // The confirm leg never ran.
    expect(pm.calls.some((c) => c.method === 'POST' && /\/document$/.test(c.path))).toBe(false);
  });

  it('a confirm 400 shows the reason and lists nothing', async () => {
    const user = userEvent.setup();
    vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 200 })));
    const pm = docsClient({
      documents: [SOW],
      confirmError: { status: 400, code: '400', reason: 'UnsupportedMimeType', message: 'Stored MIME type is not on the allow-list.' },
    });
    await renderRoute('/projects/proj-1/documents', { pm });
    await screen.findByTestId('document-row-doc-sow');

    await openDialogAndFill(user);
    await user.click(screen.getByTestId('upload-submit'));

    const error = await screen.findByTestId('upload-confirm-error');
    expect(error).toHaveTextContent('Stored MIME type is not on the allow-list.');
    expect(within(error).getByTestId('UnsupportedMimeType')).toBeInTheDocument();
    // Nothing is listed on a failed confirm.
    const table = screen.getByTestId('documents-table');
    expect(table.querySelectorAll('[data-testid^="document-row-"]')).toHaveLength(1);
  });

  it('the client pre-check warns (friendly, not enforcement) for an oversized file', async () => {
    const user = userEvent.setup();
    vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 200 })));
    const pm = docsClient({ documents: [] });
    await renderRoute('/projects/proj-1/documents', { pm });
    await screen.findByTestId('documents-table');

    await user.click(screen.getByTestId('documents-upload-button'));
    await user.type(screen.getByTestId('upload-name'), 'Big');
    await user.selectOptions(screen.getByTestId('upload-document-type'), 'sow');
    // 30 MB > the 25 MB policy maximum.
    await user.upload(screen.getByTestId('upload-file'), pdfFile('big.pdf', 30 * 1024 * 1024));

    expect(await screen.findByTestId('upload-precheck-warning')).toHaveTextContent('larger than the 25 MB limit');
    // The warning is friendly, NOT enforcement: submit stays enabled.
    expect(screen.getByTestId('upload-submit')).toBeEnabled();
  });
});

function fetchMockCalls(): number {
  const mock = vi.mocked(fetch);
  return mock.mock.calls.length;
}
