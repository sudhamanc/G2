/**
 * UploadDialog — the two-step presigned upload state machine (task 6.2;
 * design › UI › Upload dialog state machine; ADR-0023).
 *
 * Legs: (1) client pre-check from `getDocumentUploadPolicy` — friendly, NOT
 * the enforcement; (2) **intent** (`POST /document/uploadIntent`) — a TMF
 * 400 shows the server's message verbatim with the reason code as its own
 * `data-testid`, a Cedar 403 shows access-refused while a 503 (policy or
 * upstream temporarily unavailable) shows a retry message — never an access
 * refusal; (3) **PUT** the bytes
 * straight to S3 against the presigned URL (an S3 failure surfaces as
 * "upload failed — please retry"); (4) **confirm** (`POST /document`, same
 * `Idempotency-Key` retry semantics) — success closes the dialog and
 * invalidates the documents list.
 *
 * A failed leg never leaves a half-listed document: the server stored
 * nothing, so the list is untouched (spec: "SHALL NOT list the document").
 * Every leg is retryable from the failed leg.
 */
import { useMemo, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { Modal } from '@galaxy/ui-kit';
import { useApi, idempotencyKey } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';
import { useDocumentTypes, useUploadPolicy } from '@/hooks/documents';

const BASE = '/tmf-api/projectManagement/v5';

type Scope = 'project' | 'site' | 'order';
type Leg = 'intent' | 'put' | 'confirm';
type Phase = 'form' | Leg;

interface LegFailure {
  leg: Leg;
  /** TMF `Error` message verbatim (intent/confirm) or the S3 failure text (put). */
  message: string;
  /** TMF reason code (intent/confirm 400s), rendered as its own test hook. */
  reason?: string;
  /** Cedar 403 — access-refused rendering, no server message detail. */
  accessRefused?: boolean;
}

interface UploadOffer {
  uploadId: string;
  uploadUrl: string;
  mimeType: string;
}

export interface UploadDialogProps {
  projectId: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

export function UploadDialog({ projectId, open, onOpenChange }: UploadDialogProps) {
  const { pm } = useApi();
  const queryClient = useQueryClient();
  const types = useDocumentTypes();
  const policy = useUploadPolicy();

  const [name, setName] = useState('');
  const [documentType, setDocumentType] = useState('');
  const [description, setDescription] = useState('');
  const [scope, setScope] = useState<Scope>('project');
  const [scopeId, setScopeId] = useState('');
  const [file, setFile] = useState<File | null>(null);
  const [phase, setPhase] = useState<Phase>('form');
  const [failure, setFailure] = useState<LegFailure | null>(null);
  const [offer, setOffer] = useState<UploadOffer | null>(null);
  // One confirm key per dialog session: a failed confirm does not consume
  // its key, so retrying with the same key is safe and duplicate-safe.
  const [confirmKey] = useState(() => idempotencyKey());

  const busy = phase !== 'form';

  const precheckWarning = useMemo(() => {
    const pol = policy.data;
    if (!file || !pol || !Array.isArray(pol.allowedMimeTypes)) return null;
    const problems: string[] = [];
    if (typeof pol.maxFileSizeBytes === 'number' && file.size > pol.maxFileSizeBytes) {
      problems.push(`the file is larger than the ${formatBytes(pol.maxFileSizeBytes)} limit`);
    }
    if (pol.allowedMimeTypes.length > 0 && !pol.allowedMimeTypes.includes(file.type)) {
      problems.push(`the ${file.type || 'unknown'} type is not on the allow-list`);
    }
    return problems.length > 0
      ? `Heads-up: ${problems.join(' and ')}. The server enforces the limits and will reject the upload.`
      : null;
  }, [file, policy.data]);

  const formValid =
    name.trim().length > 0 &&
    documentType.length > 0 &&
    file !== null &&
    (scope === 'project' || scopeId.trim().length > 0);

  function resetLegs() {
    setPhase('form');
    setFailure(null);
    setOffer(null);
  }

  function handleClose(next: boolean) {
    if (busy) return; // never close mid-leg
    if (!next) resetLegs();
    onOpenChange(next);
  }

  async function runIntent(): Promise<UploadOffer> {
    if (!file) throw new Error('No file selected');
    const body = {
      name: name.trim(),
      documentType,
      ...(description.trim() ? { description: description.trim() } : {}),
      customerProjectId: projectId,
      ...(scope === 'site' ? { siteId: scopeId.trim() } : {}),
      ...(scope === 'order' ? { orderId: scopeId.trim() } : {}),
      mimeType: file.type || 'application/octet-stream',
      sizeBytes: file.size,
      fileName: file.name,
    };
    const { data, error } = await pm.POST(`${BASE}/document/uploadIntent`, {
      params: { header: { 'Idempotency-Key': idempotencyKey() } },
      body,
    });
    if (error) throw new ApiError({ status: 400, code: 'Unknown', reason: 'unknownError', message: 'Upload intent failed', correlationId: null, openItems: [] });
    const result = data as { uploadId: string; uploadUrl: string };
    const next: UploadOffer = { uploadId: result.uploadId, uploadUrl: result.uploadUrl, mimeType: body.mimeType };
    setOffer(next);
    return next;
  }

  async function runPut(currentOffer: UploadOffer): Promise<void> {
    if (!file) throw new Error('No file selected');
    // The PUT goes browser → S3 against the presigned URL; it carries NO
    // Cognito token (the URL is the credential) and the pinned Content-Type.
    const res = await fetch(currentOffer.uploadUrl, {
      method: 'PUT',
      headers: { 'Content-Type': currentOffer.mimeType },
      body: file,
    });
    if (!res.ok) throw new Error('upload failed');
  }

  async function runConfirm(currentOffer: UploadOffer): Promise<void> {
    if (!file) throw new Error('No file selected');
    const { data, error } = await pm.POST(`${BASE}/document`, {
      params: { header: { 'Idempotency-Key': confirmKey } },
      body: {
        uploadId: currentOffer.uploadId,
        name: name.trim(),
        documentType,
        ...(description.trim() ? { description: description.trim() } : {}),
        customerProjectId: projectId,
        ...(scope === 'site' ? { siteId: scopeId.trim() } : {}),
        ...(scope === 'order' ? { orderId: scopeId.trim() } : {}),
        mimeType: currentOffer.mimeType,
        sizeBytes: file.size,
        fileName: file.name,
      },
    });
    if (error) throw new ApiError({ status: 400, code: 'Unknown', reason: 'unknownError', message: 'Confirm failed', correlationId: null, openItems: [] });
    void data;
  }

  function toFailure(err: unknown, leg: Leg): LegFailure {
    if (err instanceof ApiError) {
      // Only a 403 (Cedar deny) is an access refusal. A 503 on this path is
      // PolicyUnavailable / PolicyServiceUnavailable / UpstreamUnavailable —
      // a transient server-side failure, so it gets a retry message, NOT an
      // access-refused message (RC-PD-5).
      if (err.status === 403) {
        return { leg, accessRefused: true, message: 'Access refused — you may not upload documents here.' };
      }
      if (err.status === 503) {
        return { leg, message: 'The document service is temporarily unavailable — please retry.' };
      }
      return { leg, message: err.parsed.message, reason: err.parsed.reason };
    }
    return { leg, message: 'Upload failed — please retry.' };
  }

  async function runLeg(leg: Leg, currentOffer?: UploadOffer | null): Promise<void> {
    try {
      if (leg === 'intent') {
        setPhase('intent');
        const nextOffer = await runIntent();
        await runLeg('put', nextOffer);
      } else if (leg === 'put') {
        const target = currentOffer ?? offer;
        if (!target) throw new Error('Missing upload offer');
        setPhase('put');
        await runPut(target);
        await runLeg('confirm', target);
      } else {
        const target = currentOffer ?? offer;
        if (!target) throw new Error('Missing upload offer');
        setPhase('confirm');
        await runConfirm(target);
        // Success: close the dialog and invalidate the list (the new row /
        // version bump appears; a failed leg listed nothing).
        queryClient.invalidateQueries({ queryKey: ['documents', projectId] });
        queryClient.invalidateQueries({ queryKey: ['docRequirementStatus', projectId] });
        setName('');
        setDescription('');
        setScopeId('');
        setFile(null);
        resetLegs();
        onOpenChange(false);
      }
    } catch (err) {
      setFailure(toFailure(err, leg));
      setPhase(leg);
    }
  }

  return (
    <Modal
      open={open}
      onOpenChange={handleClose}
      title="Upload document"
      description="Attach a document to this project, one of its sites or one of its orders."
      testId="upload-dialog"
      footer={
        <>
          <button
            type="button"
            data-testid="upload-cancel"
            disabled={busy}
            onClick={() => handleClose(false)}
            className="rounded-md border border-border px-3 py-1.5 text-sm hover:bg-muted disabled:opacity-50"
          >
            Cancel
          </button>
          {failure ? (
            <button
              type="button"
              data-testid="upload-retry"
              onClick={() => void runLeg(failure.leg)}
              className="rounded-md border border-border bg-card px-3 py-1.5 text-sm font-medium hover:bg-muted"
            >
              Retry {failure.leg}
            </button>
          ) : (
            <button
              type="button"
              data-testid="upload-submit"
              disabled={!formValid || busy}
              onClick={() => void runLeg('intent')}
              className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50"
            >
              {busy ? `${phase === 'intent' ? 'Requesting upload…' : phase === 'put' ? 'Uploading…' : 'Confirming…'}` : 'Upload'}
            </button>
          )}
        </>
      }
    >
      <form
        className="flex flex-col gap-3"
        onSubmit={(e) => {
          e.preventDefault();
          if (formValid && !busy) void runLeg('intent');
        }}
      >
        <label className="block text-sm">
          <span className="font-medium text-foreground">Document name</span>
          <input
            data-testid="upload-name"
            value={name}
            onChange={(e) => setName(e.target.value)}
            disabled={busy}
            // The contract + model allow 500 chars for the document name
            // (255 is the fileName cap) — the UI must not be stricter (RC-PD-4).
            maxLength={500}
            className="mt-1 w-full rounded-md border border-border bg-background px-2 py-1.5 text-sm disabled:opacity-50"
            placeholder="e.g. SOW-2027"
            required
          />
        </label>

        <label className="block text-sm">
          <span className="font-medium text-foreground">Type</span>
          <select
            data-testid="upload-document-type"
            value={documentType}
            onChange={(e) => setDocumentType(e.target.value)}
            disabled={busy}
            className="mt-1 w-full rounded-md border border-border bg-background px-2 py-1.5 text-sm disabled:opacity-50"
            required
          >
            <option value="">Select a type…</option>
            {(types.data ?? []).map((t) => (
              <option key={t.documentType} value={t.documentType}>
                {t.documentType}
              </option>
            ))}
          </select>
        </label>

        <fieldset className="block text-sm">
          <legend className="font-medium text-foreground">Scope</legend>
          <div className="mt-1 flex flex-wrap items-center gap-2">
            {(['project', 'site', 'order'] as Scope[]).map((s) => (
              <label key={s} className="inline-flex items-center gap-1.5">
                <input
                  type="radio"
                  name="upload-scope"
                  data-testid={`upload-scope-${s}`}
                  value={s}
                  checked={scope === s}
                  onChange={() => {
                    setScope(s);
                    setScopeId('');
                  }}
                  disabled={busy}
                />
                <span className="capitalize">{s}</span>
              </label>
            ))}
            {scope !== 'project' ? (
              <input
                data-testid="upload-scope-id"
                value={scopeId}
                onChange={(e) => setScopeId(e.target.value)}
                disabled={busy}
                placeholder={`${scope === 'site' ? 'Site' : 'Order'} id`}
                aria-label={`${scope === 'site' ? 'Site' : 'Order'} id`}
                className="w-44 rounded-md border border-border bg-background px-2 py-1.5 text-sm disabled:opacity-50"
                required
              />
            ) : null}
          </div>
        </fieldset>

        <label className="block text-sm">
          <span className="font-medium text-foreground">Description (optional)</span>
          <textarea
            data-testid="upload-description"
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            disabled={busy}
            maxLength={2000}
            rows={2}
            className="mt-1 w-full rounded-md border border-border bg-background px-2 py-1.5 text-sm disabled:opacity-50"
          />
        </label>

        <label className="block text-sm">
          <span className="font-medium text-foreground">File</span>
          <input
            type="file"
            data-testid="upload-file"
            disabled={busy}
            onChange={(e) => setFile(e.target.files?.[0] ?? null)}
            className="mt-1 block w-full text-sm file:mr-3 file:rounded-md file:border-0 file:bg-muted file:px-3 file:py-1.5 file:text-sm file:font-medium"
          />
          {file ? (
            <span className="mt-1 block text-xs text-muted-foreground" data-testid="upload-file-name">
              {file.name} · {formatBytes(file.size)} · {file.type || 'unknown type'}
            </span>
          ) : null}
        </label>

        {/* Client pre-check — friendly, NOT the enforcement (server enforces
            at intent and confirm against the stored object). */}
        {precheckWarning ? (
          <p data-testid="upload-precheck-warning" role="status" className="rounded-md border border-jeopardy/40 bg-jeopardy-bg px-3 py-2 text-xs text-foreground">
            {precheckWarning}
          </p>
        ) : null}

        {failure ? (
          <div
            data-testid={`upload-${failure.leg}-error`}
            role="alert"
            className="rounded-md border border-danger/40 bg-danger-bg px-3 py-2 text-sm text-foreground"
          >
            <p>{failure.message}</p>
            {failure.reason ? (
              <p className="mt-1 text-xs text-muted-foreground">
                Reason: <code data-testid={failure.reason}>{failure.reason}</code>
              </p>
            ) : null}
            <p className="mt-1 text-xs text-muted-foreground">Nothing was stored — the document is not listed. Retry the {failure.leg} leg.</p>
          </div>
        ) : null}
      </form>
    </Modal>
  );
}

function formatBytes(bytes: number): string {
  if (bytes >= 1_048_576) return `${(bytes / 1_048_576).toFixed(bytes % 1_048_576 === 0 ? 0 : 1)} MB`;
  if (bytes >= 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${bytes} B`;
}