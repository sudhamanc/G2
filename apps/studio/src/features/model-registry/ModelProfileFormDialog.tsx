/**
 * ModelProfileFormDialog — create/edit model profile dialog for the Model
 * registry screen (task 2.2; design › UI › Model registry screen, › Forms and
 * validation, › Command idempotency lifecycle; threat-model T4, T5, T6, I1,
 * I7, V-4, V-5, V-11).
 *
 * - Create shows the profile-name input; edit shows the name as read-only text
 *   (`model-profile-form-name-readonly`, label "Profile name (immutable)") with
 *   NO input control. No `state` field exists in the form.
 * - `secretReference` is a plain **text** input labelled "Secret reference" with
 *   `autoComplete="off"` and help text pointing out the `galaxy-model-` prefix —
 *   no credential-value control exists anywhere (no `type="password"`, no
 *   credential/api-key/token field).
 * - `baseUrl` is `type="text"` with `inputMode="url"` (never `type="url"`, so
 *   browser-native validation never blocks the server's 400); `timeoutSeconds`
 *   and `maxTokens` are `type="text"` `inputMode="numeric"` parsed with
 *   `Number(value)` (empty omitted).
 * - `fallbackProfileName` is a select of `No fallback` plus every existing
 *   profile except the profile being edited.
 * - No client-side validation rule: server 400/409 refusals are rendered
 *   verbatim (`RefusalBanner` `model-profile-form-error`).
 * - Create sends `ModelProfileCreate` (an absent fallback is omitted; the
 *   create schema rejects `null`); edit sends a minimal `ModelProfileUpdate`
 *   diff over the eight mutable fields with `fallbackProfileName: null` when
 *   cleared — never `name` or `state` — and an empty diff closes with no request.
 * - One `PendingCommand` `Idempotency-Key` per submission: reused on a 503/
 *   network Retry (same body, same key), cleared on success, an edit, 400/409
 *   and 403; a 403 calls the screen's `onAccessRefused`.
 */
import { useEffect, useState, type FormEvent } from 'react';
import { ErrorState, Modal } from '@galaxy/ui-kit';
import { RefusalBanner } from '@/components/RefusalBanner';
import { classifyCommandError, type PendingCommand } from '@/features/admin-common/adminCommand';
import { correlationIdOf } from '@/features/admin-common/adminState';
import { idempotencyKey } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';
import {
  useCreateModelProfile,
  useUpdateModelProfile,
  type ModelProfile,
  type ModelProfileCreate,
  type ModelProfileUpdate,
} from './modelRegistryQueries';

type ProfileCommandBody = ModelProfileCreate | ModelProfileUpdate;

export interface ModelProfileFormDialogProps {
  /** Controlled open state. */
  open: boolean;
  /** Called with the next open state (cancel, Escape, overlay). */
  onOpenChange: (open: boolean) => void;
  /** Existing profile to edit; omitted creates a new profile. */
  profile?: ModelProfile;
  /** Existing profiles offered as fallback choices (the edited profile is excluded). */
  profiles: readonly ModelProfile[];
  /** Called when a save is refused with 403 so the screen can switch to AccessRefused. */
  onAccessRefused?: (error: ApiError) => void;
}

const INPUT_CLASS =
  'w-full rounded-md border border-border bg-background px-2 py-1.5 text-sm text-foreground disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';
const SECONDARY_BUTTON_CLASS =
  'rounded-md border border-border px-3 py-1.5 text-sm hover:bg-muted disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';
const PRIMARY_BUTTON_CLASS =
  'rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';

/** Parse a numeric text input; an empty value is omitted from the body (D9). */
function parseNumeric(raw: string): number | undefined {
  const trimmed = raw.trim();
  if (trimmed === '') return undefined;
  return Number(trimmed);
}

function toAuthType(value: string): ModelProfile['authType'] {
  return value === 'oauth2ClientCredentials' ? 'oauth2ClientCredentials' : 'apiKey';
}

function isSameBody(left: ProfileCommandBody, right: ProfileCommandBody): boolean {
  return JSON.stringify(left) === JSON.stringify(right);
}

export function ModelProfileFormDialog({
  open,
  onOpenChange,
  profile,
  profiles,
  onAccessRefused,
}: ModelProfileFormDialogProps) {
  const editing = profile !== undefined;

  const [name, setName] = useState('');
  const [provider, setProvider] = useState('');
  const [baseUrl, setBaseUrl] = useState('');
  const [modelId, setModelId] = useState('');
  const [authType, setAuthType] = useState<ModelProfile['authType']>('apiKey');
  const [secretReference, setSecretReference] = useState('');
  const [timeoutText, setTimeoutText] = useState('');
  const [maxTokensText, setMaxTokensText] = useState('');
  const [fallbackProfileName, setFallbackProfileName] = useState('');
  const [failure, setFailure] = useState<unknown>(null);
  const [pending, setPending] = useState<PendingCommand<ProfileCommandBody> | null>(null);
  const [busy, setBusy] = useState(false);

  const createProfile = useCreateModelProfile();
  const updateProfile = useUpdateModelProfile();

  // Seed the form from the profile each time the dialog opens or the profile changes.
  useEffect(() => {
    if (!open) return;
    setName(profile?.name ?? '');
    setProvider(profile?.provider ?? '');
    setBaseUrl(profile?.baseUrl ?? '');
    setModelId(profile?.modelId ?? '');
    setAuthType(profile?.authType ?? 'apiKey');
    setSecretReference(profile?.secretReference ?? '');
    setTimeoutText(profile ? String(profile.timeoutSeconds) : '');
    setMaxTokensText(profile ? String(profile.maxTokens) : '');
    setFallbackProfileName(profile?.fallbackProfileName ?? '');
    setFailure(null);
    setPending(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, profile?.id]);

  function clearFeedback() {
    setFailure(null);
    setPending(null);
  }

  // Every existing profile except the profile being edited may be chosen as fallback.
  const fallbackOptions = profiles
    .filter((option) => option.name !== profile?.name)
    .map((option) => option.name);

  function buildAttempt(): PendingCommand<ProfileCommandBody> | null {
    const timeoutSeconds = parseNumeric(timeoutText);
    const maxTokens = parseNumeric(maxTokensText);
    if (!editing) {
      // The create schema rejects `null` fallback, so an absent choice is omitted.
      const body = {
        name,
        provider,
        baseUrl,
        modelId,
        authType,
        secretReference,
        ...(timeoutSeconds !== undefined ? { timeoutSeconds } : {}),
        ...(maxTokens !== undefined ? { maxTokens } : {}),
        ...(fallbackProfileName ? { fallbackProfileName } : {}),
      } as ModelProfileCreate;
      return { key: idempotencyKey(), kind: 'create', body };
    }
    if (!profile) return null;
    const patch: ModelProfileUpdate = {};
    if (provider !== profile.provider) patch.provider = provider;
    if (baseUrl !== profile.baseUrl) patch.baseUrl = baseUrl;
    if (modelId !== profile.modelId) patch.modelId = modelId;
    if (authType !== profile.authType) patch.authType = authType;
    if (secretReference !== profile.secretReference) patch.secretReference = secretReference;
    if (timeoutSeconds !== undefined && timeoutSeconds !== profile.timeoutSeconds) {
      patch.timeoutSeconds = timeoutSeconds;
    }
    if (maxTokens !== undefined && maxTokens !== profile.maxTokens) {
      patch.maxTokens = maxTokens;
    }
    const clearedFallback = fallbackProfileName === '' ? null : fallbackProfileName;
    if (clearedFallback !== (profile.fallbackProfileName ?? null)) {
      patch.fallbackProfileName = clearedFallback;
    }
    if (Object.keys(patch).length === 0) return null;
    return { key: idempotencyKey(), kind: 'update', targetId: profile.id, body: patch };
  }

  async function executeSave(command: PendingCommand<ProfileCommandBody>) {
    if (busy) return;
    setBusy(true);
    setFailure(null);
    try {
      if (command.kind === 'create') {
        await createProfile.mutateAsync({
          body: command.body as ModelProfileCreate,
          idempotencyKey: command.key,
        });
      } else {
        await updateProfile.mutateAsync({
          id: command.targetId ?? profile?.id ?? '',
          patch: command.body as ModelProfileUpdate,
          idempotencyKey: command.key,
        });
      }
      setPending(null);
      setFailure(null);
      onOpenChange(false);
    } catch (error) {
      setFailure(error);
      const outcome = classifyCommandError(error);
      if (outcome === 'refusal') {
        // 400/409: clear the pending key; the next edit is a new submission.
        setPending(null);
      } else if (outcome === 'forbidden') {
        setPending(null);
        if (error instanceof ApiError) onAccessRefused?.(error);
      } else {
        // 503/network: keep the same body and Idempotency-Key for the Retry.
        setPending(command);
      }
    } finally {
      setBusy(false);
    }
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    setFailure(null);
    const attempt = buildAttempt();
    if (!attempt) {
      setPending(null);
      onOpenChange(false);
      return;
    }
    const command: PendingCommand<ProfileCommandBody> =
      pending &&
      pending.kind === attempt.kind &&
      pending.targetId === attempt.targetId &&
      isSameBody(pending.body, attempt.body)
        ? { ...attempt, key: pending.key }
        : attempt;
    setPending(command);
    await executeSave(command);
  }

  function handleRetry() {
    if (!pending || busy) return;
    void executeSave(pending);
  }

  const outcome = failure === null ? null : classifyCommandError(failure);
  const apiFailure = failure instanceof ApiError ? failure : null;
  const refusal = outcome === 'refusal' && apiFailure ? apiFailure : null;
  const retryableFailure = outcome === 'retryable' ? failure : null;

  return (
    <Modal
      open={open}
      onOpenChange={(next) => {
        if (!busy) onOpenChange(next);
      }}
      title={editing && profile ? `Edit model profile — ${profile.name}` : 'New model profile'}
      description={
        editing && profile
          ? `Update the mutable configuration of profile ${profile.name}. The name and state are not editable here.`
          : 'Create a bring-your-own-model profile. Enter a secret reference only — never a credential value.'
      }
      testId="model-profile-form-dialog"
    >
      <form onSubmit={handleSubmit} className="flex flex-col gap-3">
        {refusal ? (
          <RefusalBanner
            prefix="model-profile-form-error"
            reason={refusal.reason}
            message={refusal.parsed.message}
            correlationId={refusal.parsed.correlationId}
          />
        ) : null}
        {retryableFailure !== null ? (
          <ErrorState
            error={
              retryableFailure instanceof Error
                ? retryableFailure
                : new Error('The model profile save failed.')
            }
            correlationId={correlationIdOf(retryableFailure)}
            onRetry={handleRetry}
            title="Could not save model profile"
            testId="model-profile-form-error-state"
          />
        ) : null}

        {editing && profile ? (
          <div className="flex flex-col gap-1 text-sm">
            <span className="font-medium text-foreground">Profile name (immutable)</span>
            <p
              data-testid="model-profile-form-name-readonly"
              className="rounded-md border border-border bg-muted/40 px-2 py-1.5 text-sm text-foreground"
            >
              {profile.name}
            </p>
          </div>
        ) : (
          <label className="flex flex-col gap-1 text-sm">
            <span className="font-medium text-foreground">Profile name</span>
            <input
              data-testid="model-profile-form-name"
              value={name}
              disabled={busy}
              autoComplete="off"
              onChange={(event) => {
                setName(event.target.value);
                clearFeedback();
              }}
              className={INPUT_CLASS}
            />
          </label>
        )}

        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium text-foreground">Provider</span>
          <input
            data-testid="model-profile-form-provider"
            value={provider}
            disabled={busy}
            autoComplete="off"
            onChange={(event) => {
              setProvider(event.target.value);
              clearFeedback();
            }}
            className={INPUT_CLASS}
          />
        </label>

        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium text-foreground">Base URL</span>
          <input
            data-testid="model-profile-form-base-url"
            type="text"
            inputMode="url"
            value={baseUrl}
            disabled={busy}
            autoComplete="off"
            onChange={(event) => {
              setBaseUrl(event.target.value);
              clearFeedback();
            }}
            className={INPUT_CLASS}
          />
        </label>

        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium text-foreground">Model identifier</span>
          <input
            data-testid="model-profile-form-model-id"
            value={modelId}
            disabled={busy}
            autoComplete="off"
            onChange={(event) => {
              setModelId(event.target.value);
              clearFeedback();
            }}
            className={INPUT_CLASS}
          />
        </label>

        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium text-foreground">Auth type</span>
          <select
            data-testid="model-profile-form-auth-type"
            value={authType}
            disabled={busy}
            onChange={(event) => {
              setAuthType(toAuthType(event.target.value));
              clearFeedback();
            }}
            className={INPUT_CLASS}
          >
            <option value="apiKey">apiKey</option>
            <option value="oauth2ClientCredentials">oauth2ClientCredentials</option>
          </select>
        </label>

        <div className="flex flex-col gap-1 text-sm">
          <label className="flex flex-col gap-1">
            <span className="font-medium text-foreground">Secret reference</span>
            <input
              data-testid="model-profile-form-secret-reference"
              type="text"
              value={secretReference}
              disabled={busy}
              autoComplete="off"
              aria-describedby="model-profile-form-secret-help"
              onChange={(event) => {
                setSecretReference(event.target.value);
                clearFeedback();
              }}
              className={INPUT_CLASS}
            />
          </label>
          <p
            id="model-profile-form-secret-help"
            data-testid="model-profile-form-secret-help"
            className="text-xs text-muted-foreground"
          >
            A Secrets Manager ARN or name under the <code>galaxy-model-</code> prefix — never a
            credential value.
          </p>
        </div>

        <div className="grid grid-cols-2 gap-3">
          <label className="flex flex-col gap-1 text-sm">
            <span className="font-medium text-foreground">Timeout (s)</span>
            <input
              data-testid="model-profile-form-timeout"
              type="text"
              inputMode="numeric"
              value={timeoutText}
              disabled={busy}
              autoComplete="off"
              onChange={(event) => {
                setTimeoutText(event.target.value);
                clearFeedback();
              }}
              className={INPUT_CLASS}
            />
          </label>
          <label className="flex flex-col gap-1 text-sm">
            <span className="font-medium text-foreground">Max tokens</span>
            <input
              data-testid="model-profile-form-max-tokens"
              type="text"
              inputMode="numeric"
              value={maxTokensText}
              disabled={busy}
              autoComplete="off"
              onChange={(event) => {
                setMaxTokensText(event.target.value);
                clearFeedback();
              }}
              className={INPUT_CLASS}
            />
          </label>
        </div>

        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium text-foreground">Fallback profile</span>
          <select
            data-testid="model-profile-form-fallback"
            value={fallbackProfileName}
            disabled={busy}
            onChange={(event) => {
              setFallbackProfileName(event.target.value);
              clearFeedback();
            }}
            className={INPUT_CLASS}
          >
            <option value="">No fallback</option>
            {fallbackOptions.map((optionName) => (
              <option key={optionName} value={optionName}>
                {optionName}
              </option>
            ))}
          </select>
        </label>

        <div className="mt-1 flex flex-wrap items-center justify-end gap-2">
          <button
            type="button"
            data-testid="model-profile-form-cancel"
            disabled={busy}
            onClick={() => onOpenChange(false)}
            className={SECONDARY_BUTTON_CLASS}
          >
            Cancel
          </button>
          <button
            type="submit"
            data-testid="model-profile-form-save"
            disabled={busy}
            className={PRIMARY_BUTTON_CLASS}
          >
            {busy ? 'Saving…' : editing ? 'Save changes' : 'Create profile'}
          </button>
        </div>
      </form>
    </Modal>
  );
}
