/**
 * /projects/:projectId/documents/:documentId — document detail (task 6.3).
 *
 * Metadata, a version-history drawer (`listDocumentVersion`, oldest first,
 * current marked) and per-version Download via `getDocumentContent` → open
 * the presigned URL (a 15-minute bearer credential for one object; opened in
 * a new tab, never logged).
 *
 * Authorization mirrors the API (never the only enforcement): a direct
 * navigation to another customer's document id renders the access-refused
 * state from the API's 403 — no document metadata or content is displayed.
 */
import { useEffect, useState } from 'react';
import { Link } from '@tanstack/react-router';
import { ErrorState, Skeleton, StatusBadge } from '@galaxy/ui-kit';
import { useApi } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';
import { useLiveEvents } from '@/lib/events/LiveEventsProvider';
import { useDocument, useDocumentVersions, type DocumentVersion } from '@/hooks/documents';

const BASE = '/tmf-api/projectManagement/v5';

function formatTimestamp(value?: string | null): string {
  if (!value) return '—';
  try {
    return new Date(value).toLocaleString();
  } catch {
    return value;
  }
}

function formatBytes(bytes?: number): string {
  if (bytes === undefined || bytes === null) return '—';
  if (bytes >= 1_048_576) return `${(bytes / 1_048_576).toFixed(1)} MB`;
  if (bytes >= 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${bytes} B`;
}

export function DocumentDetailView({ projectId, documentId }: { projectId: string; documentId: string }) {
  const { pm } = useApi();
  const { subscribeProject } = useLiveEvents();
  const document = useDocument(documentId);
  const versions = useDocumentVersions(documentId);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [downloadError, setDownloadError] = useState<string | null>(null);

  // Live: version-badge bumps and version-list invalidation ride the project
  // channel (task 6.6).
  useEffect(() => subscribeProject(projectId), [projectId, subscribeProject]);

  if (document.isLoading) {
    return (
      <div data-testid="document-loading" role="status" className="flex flex-col gap-3">
        <Skeleton className="h-8 w-1/2" />
        <Skeleton className="h-32 w-full" />
      </div>
    );
  }

  // Access-refused: another customer's document (or no access) — the API's
  // 403 discloses no metadata; render the refusal, nothing else.
  if (document.error instanceof ApiError && document.error.isAccessRefused) {
    return (
      <section data-testid="document-access-refused" role="alert" className="rounded-lg border border-danger/40 bg-danger-bg px-5 py-4">
        <p className="text-sm font-semibold text-foreground">Access refused</p>
        <p className="mt-1 text-sm text-muted-foreground">
          This document belongs to another customer or you do not have access to it. No document metadata or content is displayed.
        </p>
        <Link to="/projects/$projectId/documents" params={{ projectId }} className="mt-2 inline-block text-sm underline-offset-2 hover:underline">
          ← Back to documents
        </Link>
      </section>
    );
  }

  if (document.error || !document.data) {
    return (
      <ErrorState
        error={document.error ?? new Error('Document not found')}
        onRetry={document.refetch}
        title="Document unavailable"
        testId="document-error"
      />
    );
  }

  const doc = document.data;

  async function download(version?: number) {
    setDownloadError(null);
    try {
      const { data, error } = await pm.POST(`${BASE}/document/{id}/content`, {
        params: {
          path: { id: documentId },
          ...(version !== undefined ? { query: { version } } : {}),
        },
      });
      if (error) throw new Error('Download offer failed');
      const offer = data as { downloadUrl: string };
      // The presigned URL is a short-lived bearer credential for one object:
      // open it in a new tab; never log it.
      window.open(offer.downloadUrl, '_blank', 'noopener,noreferrer');
    } catch (err) {
      setDownloadError(err instanceof Error ? err.message : 'Download failed — please retry.');
    }
  }

  const versionRows = versions.data ?? [];

  return (
    <section aria-labelledby="document-heading" className="flex flex-col gap-4">
      <header className="flex flex-col gap-1">
        <h2 id="document-heading" className="text-base font-semibold text-foreground" data-testid="document-name">
          {doc.name}
        </h2>
        <Link
          to="/projects/$projectId/documents"
          params={{ projectId }}
          className="text-sm text-muted-foreground underline-offset-2 hover:underline"
        >
          ← Back to documents
        </Link>
      </header>

      <dl className="grid grid-cols-1 gap-x-6 gap-y-2 rounded-lg border border-border bg-card px-4 py-3 text-sm sm:grid-cols-2" data-testid="document-metadata">
        <div>
          <dt className="font-medium text-muted-foreground">Type</dt>
          <dd data-testid="document-type">{doc.documentType}</dd>
        </div>
        <div>
          <dt className="font-medium text-muted-foreground">Scope</dt>
          <dd data-testid="document-scope">
            {doc.siteId ? `Site ${doc.siteId}` : doc.orderId ? `Order ${doc.orderId}` : 'Project'}
          </dd>
        </div>
        <div>
          <dt className="font-medium text-muted-foreground">Current version</dt>
          <dd>
            <StatusBadge status="active" tone="info" label={`v${doc.version}`} testId="document-current-version" />
          </dd>
        </div>
        <div>
          <dt className="font-medium text-muted-foreground">Author</dt>
          <dd data-testid="document-author">{doc.relatedParty?.[0]?.id ?? '—'}</dd>
        </div>
        <div>
          <dt className="font-medium text-muted-foreground">File</dt>
          <dd data-testid="document-file">
            {doc.fileName ?? '—'} · {doc.mimeType} · {formatBytes(doc.sizeBytes)}
          </dd>
        </div>
        <div>
          <dt className="font-medium text-muted-foreground">Attached</dt>
          <dd data-testid="document-dates">
            {formatTimestamp(doc.createdDate)} · updated {formatTimestamp(doc.lastUpdated)}
          </dd>
        </div>
        {doc.description ? (
          <div className="sm:col-span-2">
            <dt className="font-medium text-muted-foreground">Description</dt>
            <dd data-testid="document-description">{doc.description}</dd>
          </div>
        ) : null}
      </dl>

      <div className="flex flex-wrap gap-2">
        <button
          type="button"
          data-testid="document-download-current"
          onClick={() => void download()}
          className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
        >
          Download current version
        </button>
        <button
          type="button"
          data-testid="document-versions-button"
          aria-expanded={drawerOpen}
          aria-controls="document-versions-drawer"
          onClick={() => setDrawerOpen((v) => !v)}
          className="rounded-md border border-border bg-card px-3 py-1.5 text-sm font-medium hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
        >
          Version history
        </button>
      </div>

      {downloadError ? (
        <p role="alert" data-testid="document-download-error" className="text-sm text-danger">
          {downloadError}
        </p>
      ) : null}

      {drawerOpen ? (
        <div
          id="document-versions-drawer"
          data-testid="document-versions-drawer"
          role="region"
          aria-label="Version history"
          className="rounded-lg border border-border bg-card"
        >
          {versions.isLoading ? (
            <div className="flex flex-col gap-2 p-4" role="status">
              <Skeleton className="h-8 w-full" />
              <Skeleton className="h-8 w-full" />
            </div>
          ) : versions.error ? (
            <div className="p-4">
              <ErrorState error={versions.error} onRetry={versions.refetch} title="Version history unavailable" testId="document-versions-error" />
            </div>
          ) : (
            <ul className="divide-y divide-border">
              {versionRows.map((version) => (
                <VersionRow key={version.id} version={version} onDownload={download} />
              ))}
            </ul>
          )}
        </div>
      ) : null}
    </section>
  );
}

function VersionRow({
  version,
  onDownload,
}: {
  version: DocumentVersion;
  onDownload: (version?: number) => void;
}) {
  return (
    <li data-testid={`document-version-row-${version.version}`} className="flex flex-wrap items-center justify-between gap-2 px-4 py-2.5 text-sm">
      <div className="flex items-center gap-2">
        <span className="font-medium text-foreground">Version {version.version}</span>
        {version.current ? <StatusBadge status="complete" tone="success" label="current" testId={`document-version-current-${version.version}`} /> : null}
        <span className="text-muted-foreground">
          {version.fileName} · {formatBytes(version.sizeBytes)} · {version.author} · {formatTimestamp(version.createdDate)}
        </span>
      </div>
      <button
        type="button"
        data-testid={`document-download-v${version.version}`}
        onClick={() => onDownload(version.version)}
        className="rounded-md border border-border px-2.5 py-1 text-xs font-medium hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
      >
        Download v{version.version}
      </button>
    </li>
  );
}