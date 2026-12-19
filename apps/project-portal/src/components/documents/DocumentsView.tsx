/**
 * /projects/:projectId/documents — the documents area (task 6.2).
 *
 * List (name, type, scope, current version, author, upload date) with type +
 * scope filters, the project-level required-document gap banner, and the
 * Upload action opening the three-leg upload dialog. A failed upload leg
 * never leaves a half-listed document (the server stored nothing; the list
 * is only invalidated on a successful confirm).
 *
 * Stored-XSS: document names, descriptions and file names render as React
 * text nodes — escaped by construction; no `dangerouslySetInnerHTML`.
 */
import { useEffect, useState } from 'react';
import { Link } from '@tanstack/react-router';
import { DataTable, EmptyState, StatusBadge, type ColumnDef } from '@galaxy/ui-kit';
import { useCapabilities } from '@/hooks/useCapabilities';
import { useDocumentTypes, useDocuments, type Document } from '@/hooks/documents';
import { useLiveEvents } from '@/lib/events/LiveEventsProvider';
import { readOnlyHidden } from '@/lib/readOnlyHidden';
import { GapIndicator } from './GapIndicator';
import { UploadDialog } from './UploadDialog';

type ScopeFilter = 'all' | 'project' | 'site' | 'order';

function scopeLabel(doc: Document): string {
  if (doc.siteId) return `Site ${doc.siteId}`;
  if (doc.orderId) return `Order ${doc.orderId}`;
  return 'Project';
}

function authorOf(doc: Document): string {
  return doc.relatedParty?.[0]?.id ?? '—';
}

function formatTimestamp(value?: string | null): string {
  if (!value) return '—';
  try {
    return new Date(value).toLocaleString();
  } catch {
    return value;
  }
}

export function DocumentsView({ projectId }: { projectId: string }) {
  const { can } = useCapabilities();
  const { subscribeProject } = useLiveEvents();
  const [typeFilter, setTypeFilter] = useState('');
  const [scopeFilter, setScopeFilter] = useState<ScopeFilter>('all');
  const [uploadOpen, setUploadOpen] = useState(false);

  const types = useDocumentTypes();
  const documents = useDocuments(projectId, typeFilter ? { documentType: typeFilter } : {});

  // Live: the project channel carries the document events (task 6.6) — the
  // bridge patches the list cache; the ≤30 s fallback poll stays the backstop.
  useEffect(() => subscribeProject(projectId), [projectId, subscribeProject]);

  const rows = (documents.data ?? []).filter((doc) => {
    if (scopeFilter === 'all') return true;
    if (scopeFilter === 'project') return !doc.siteId && !doc.orderId;
    if (scopeFilter === 'site') return Boolean(doc.siteId);
    return Boolean(doc.orderId);
  });

  const columns: ColumnDef<Document>[] = [
    {
      header: 'Name',
      render: (doc) => (
        <Link
          to="/projects/$projectId/documents/$documentId"
          params={{ projectId, documentId: doc.id }}
          className="font-medium text-foreground underline-offset-2 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
        >
          {doc.name}
        </Link>
      ),
    },
    { header: 'Type', render: (doc) => doc.documentType },
    { header: 'Scope', render: (doc) => scopeLabel(doc) },
    {
      header: 'Version',
      render: (doc) => <StatusBadge status="active" tone="info" label={`v${doc.version}`} testId={`document-version-${doc.id}`} />,
    },
    { header: 'Author', render: (doc) => authorOf(doc) },
    { header: 'Uploaded', render: (doc) => formatTimestamp(doc.lastUpdated) },
  ];

  return (
    <section aria-labelledby="documents-heading" className="flex flex-col gap-4">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 id="documents-heading" className="text-base font-semibold text-foreground">
            Documents
          </h2>
          <Link
            to="/projects/$projectId"
            params={{ projectId }}
            className="text-sm text-muted-foreground underline-offset-2 hover:underline"
          >
            ← Back to project
          </Link>
        </div>
        {can(readOnlyHidden.documentUpload) ? (
          <button
            type="button"
            data-testid="documents-upload-button"
            onClick={() => setUploadOpen(true)}
            className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
          >
            Upload
          </button>
        ) : null}
      </header>

      {/* Project-level required-document gap banner (task 6.4). */}
      <GapIndicator projectId={projectId} testId="gap-indicator-project" label="Required documents" />

      <div className="flex flex-wrap items-end gap-3">
        <label className="block text-sm">
          <span className="font-medium text-foreground">Type</span>
          <select
            data-testid="documents-filter-type"
            value={typeFilter}
            onChange={(e) => setTypeFilter(e.target.value)}
            className="mt-1 block rounded-md border border-border bg-background px-2 py-1.5 text-sm"
          >
            <option value="">All types</option>
            {(types.data ?? []).map((t) => (
              <option key={t.documentType} value={t.documentType}>
                {t.documentType}
              </option>
            ))}
          </select>
        </label>
        <label className="block text-sm">
          <span className="font-medium text-foreground">Scope</span>
          <select
            data-testid="documents-filter-scope"
            value={scopeFilter}
            onChange={(e) => setScopeFilter(e.target.value as ScopeFilter)}
            className="mt-1 block rounded-md border border-border bg-background px-2 py-1.5 text-sm"
          >
            <option value="all">All scopes</option>
            <option value="project">Project</option>
            <option value="site">Site</option>
            <option value="order">Order</option>
          </select>
        </label>
      </div>

      <div data-testid="documents-table">
        <DataTable
          caption="Project documents"
          columns={columns}
          rows={rows}
          rowKey={(doc) => doc.id}
          rowTestId="document-row"
          isLoading={documents.isLoading}
          error={documents.error}
          onRetry={documents.refetch}
          empty={
            <EmptyState
              title="No documents attached yet"
              description="Upload a project, site or order document — SOWs, permits, handoff forms and more."
            />
          }
        />
      </div>

      <UploadDialog projectId={projectId} open={uploadOpen} onOpenChange={setUploadOpen} />
    </section>
  );
}
