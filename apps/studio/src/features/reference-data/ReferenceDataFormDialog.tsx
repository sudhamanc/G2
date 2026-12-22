/**
 * Reference-data create/edit dialog (design › UI).
 *
 * - Type select is RESTRICTED to the component's fixed types (create only —
 *   `type`/`code` are immutable on edit).
 * - `JsonEditor` for `attributes`: values preserved, never schema-checked
 *   per type (only JSON syntax is checked client-side).
 * - The server's TMF 400 message (e.g. the catch-all rejection naming the
 *   reserved value) renders in the form's error banner — there is NO
 *   client-side catch-all rule (design › UI; the spec's "UI surfaces the
 *   catch-all rejection" scenario is the server message).
 */
import { useEffect, useState, type FormEvent } from 'react';
import { Modal } from '@galaxy/ui-kit';
import { ApiError } from '@/lib/api/errors';
import { JsonEditor, parseAttributesJson } from './JsonEditor';
import {
  useCreateReferenceData,
  useUpdateReferenceData,
  type ReferenceDataEntry,
} from './useReferenceData';
import { typesFor, type ReferenceDataComponent } from './referenceDataConfig';

export interface ReferenceDataFormDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  component: ReferenceDataComponent;
  /** The entry being edited; `undefined` = create mode. */
  entry?: ReferenceDataEntry;
}

interface FormState {
  type: string;
  code: string;
  name: string;
  description: string;
  attributesText: string;
}

function initialState(component: ReferenceDataComponent, entry?: ReferenceDataEntry): FormState {
  if (entry) {
    return {
      type: entry.type,
      code: entry.code,
      name: entry.name,
      description: entry.description ?? '',
      // Values preserved byte-for-byte where the server round-trips them.
      attributesText: entry.attributes ? JSON.stringify(entry.attributes, null, 2) : '',
    };
  }
  const [firstType] = typesFor(component);
  return { type: firstType ?? '', code: '', name: '', description: '', attributesText: '' };
}

export function ReferenceDataFormDialog({ open, onOpenChange, component, entry }: ReferenceDataFormDialogProps) {
  const editing = entry !== undefined;
  const [form, setForm] = useState<FormState>(() => initialState(component, entry));
  const [syntaxError, setSyntaxError] = useState<string | null>(null);
  const create = useCreateReferenceData(component);
  const update = useUpdateReferenceData(component);
  const mutation = editing ? update : create;

  // Re-seed the form whenever the dialog opens for a different entry.
  useEffect(() => {
    if (open) {
      setForm(initialState(component, entry));
      setSyntaxError(null);
      mutation.reset();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, entry, component]);

  const serverError = mutation.error instanceof ApiError ? mutation.error.parsed.message : mutation.error ? mutation.error.message : null;

  async function handleSubmit(event: FormEvent) {
    event.preventDefault();
    setSyntaxError(null);
    const parsed = parseAttributesJson(form.attributesText);
    if (!parsed.ok) {
      setSyntaxError(parsed.error);
      return;
    }
    try {
      if (editing && entry) {
        await update.mutateAsync({
          id: entry.id,
          patch: {
            name: form.name,
            ...(form.description ? { description: form.description } : {}),
            ...(parsed.value !== undefined ? { attributes: parsed.value } : {}),
          },
        });
      } else {
        await create.mutateAsync({
          type: form.type,
          code: form.code,
          name: form.name,
          ...(form.description ? { description: form.description } : {}),
          ...(parsed.value !== undefined ? { attributes: parsed.value } : {}),
        });
      }
    } catch {
      // The server's TMF message renders in the error banner (mutation.error);
      // the dialog stays open so the user can correct the value.
      return;
    }
    onOpenChange(false);
  }

  const busy = mutation.isPending;

  return (
    <Modal
      open={open}
      onOpenChange={(next) => {
        if (!busy) onOpenChange(next);
      }}
      title={editing ? `Edit reference data — ${entry.code}` : 'Create reference data entry'}
      description={
        editing
          ? 'Type and code are immutable; name, description and attributes are editable.'
          : 'Entries start active. Codes are unique within a type; reserved catch-all values are rejected by the server.'
      }
      testId="reference-data-form-dialog"
    >
      {serverError ? (
        <div
          role="alert"
          data-testid="reference-data-error-banner"
          className="mb-3 rounded-md border border-danger/40 bg-danger-bg px-3 py-2 text-sm text-danger"
        >
          {serverError}
        </div>
      ) : null}
      <form id="reference-data-form" onSubmit={handleSubmit} className="flex flex-col gap-3">
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <label className="flex flex-col gap-1 text-sm">
            <span className="font-medium text-foreground">Type</span>
            <select
              data-testid="reference-data-field-type"
              value={form.type}
              disabled={editing || busy}
              required
              onChange={(e) => setForm((f) => ({ ...f, type: e.target.value }))}
              className="rounded-md border border-border bg-background px-2 py-1.5 text-sm text-foreground disabled:opacity-60 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
            >
              {typesFor(component).map((t) => (
                <option key={t} value={t}>
                  {t}
                </option>
              ))}
            </select>
          </label>
          <label className="flex flex-col gap-1 text-sm">
            <span className="font-medium text-foreground">Code</span>
            <input
              data-testid="reference-data-field-code"
              value={form.code}
              disabled={editing || busy}
              required
              maxLength={128}
              placeholder="SITE_ACCESS_DENIED"
              onChange={(e) => setForm((f) => ({ ...f, code: e.target.value }))}
              className="rounded-md border border-border bg-background px-2 py-1.5 text-sm text-foreground disabled:opacity-60 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
            />
          </label>
        </div>
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium text-foreground">Name</span>
          <input
            data-testid="reference-data-field-name"
            value={form.name}
            disabled={busy}
            required
            onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
            className="rounded-md border border-border bg-background px-2 py-1.5 text-sm text-foreground disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
          />
        </label>
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium text-foreground">Description</span>
          <input
            data-testid="reference-data-field-description"
            value={form.description}
            disabled={busy}
            maxLength={2000}
            onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))}
            className="rounded-md border border-border bg-background px-2 py-1.5 text-sm text-foreground disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
          />
        </label>
        <JsonEditor
          testId="reference-data-field-attributes"
          value={form.attributesText}
          disabled={busy}
          onChange={(next) => {
            setForm((f) => ({ ...f, attributesText: next }));
            setSyntaxError(null);
          }}
          hint="Typed key-value JSON. Values are preserved as-is and never schema-checked per type."
        />
        {syntaxError ? (
          <p role="alert" data-testid="reference-data-attributes-syntax-error" className="text-sm text-danger">
            {syntaxError}
          </p>
        ) : null}
        <div className="mt-1 flex justify-end gap-2">
          <button
            type="button"
            data-testid="reference-data-form-cancel"
            disabled={busy}
            onClick={() => onOpenChange(false)}
            className="rounded-md border border-border px-3 py-1.5 text-sm hover:bg-muted disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
          >
            Cancel
          </button>
          <button
            type="submit"
            data-testid="reference-data-submit"
            disabled={busy}
            className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"
          >
            {busy ? 'Saving…' : editing ? 'Save changes' : 'Create entry'}
          </button>
        </div>
      </form>
    </Modal>
  );
}
