/**
 * AgentBindingDialog — bind / rebind agent dialog for the Model registry
 * screen (task 2.2; design › UI › Model registry screen, › Forms and
 * validation, › Command idempotency lifecycle; threat-model T4, T5, T6, E5,
 * I7, V-11).
 *
 * - Rebind shows the agent read-only (`agent-binding-form-agent-readonly`);
 *   bind shows an agent text input (`agent-binding-form-agent`) whose value is
 *   trimmed for the body — a blank agent is left to the server's 400.
 * - The profile select lists **only active profiles** from the loaded profiles
 *   list plus the placeholder `Select an active profile` (`value=""`, not
 *   submittable). With no active profile the hint `agent-binding-form-no-active`
 *   shows and the save button stays disabled, sending no request.
 * - Rebind sends `PATCH /agentModelBinding/{id}` merge-patch `{ profileName }`;
 *   bind sends `POST /agentModelBinding` `{ agent, profileName }`. Exactly one
 *   request per submit, carrying the `PendingCommand` `Idempotency-Key`.
 * - Closing without saving sends nothing and discards the pending key. Outcomes:
 *   2xx closes and `onSettled` invalidates `agentBindings`; 400/409 renders the
 *   refusal banner (`agent-binding-form-error`) verbatim; 403 calls the screen's
 *   `onAccessRefused`; 503/network renders `ErrorState`
 *   `agent-binding-form-error-state` with Retry re-sending the same body and
 *   the same key.
 */
import { useEffect, useState, type FormEvent } from 'react';
import { ErrorState, Modal } from '@galaxy/ui-kit';
import { RefusalBanner } from '@/components/RefusalBanner';
import { classifyCommandError, type PendingCommand } from '@/features/admin-common/adminCommand';
import { correlationIdOf } from '@/features/admin-common/adminState';
import { idempotencyKey } from '@/lib/api/clients';
import { ApiError } from '@/lib/api/errors';
import {
  useCreateAgentBinding,
  useRebindAgent,
  type AgentModelBinding,
  type AgentModelBindingCreate,
  type AgentModelBindingUpdate,
  type ModelProfile,
} from './modelRegistryQueries';

type BindingCommandBody = AgentModelBindingCreate | AgentModelBindingUpdate;

export interface AgentBindingDialogProps {
  /** Controlled open state. */
  open: boolean;
  /** Called with the next open state (cancel, Escape, overlay). */
  onOpenChange: (open: boolean) => void;
  /** Existing binding to rebind; omitted binds a new agent. */
  binding?: AgentModelBinding;
  /** Loaded model profiles; only the active ones are offered as choices. */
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

function isSameBody(left: BindingCommandBody, right: BindingCommandBody): boolean {
  return JSON.stringify(left) === JSON.stringify(right);
}

export function AgentBindingDialog({
  open,
  onOpenChange,
  binding,
  profiles,
  onAccessRefused,
}: AgentBindingDialogProps) {
  const rebinding = binding !== undefined;

  const activeProfiles = profiles.filter((profile) => profile.state === 'active');
  const activeNames = activeProfiles.map((profile) => profile.name);

  const [agent, setAgent] = useState('');
  const [profileName, setProfileName] = useState('');
  const [failure, setFailure] = useState<unknown>(null);
  const [pending, setPending] = useState<PendingCommand<BindingCommandBody> | null>(null);
  const [busy, setBusy] = useState(false);

  const createBinding = useCreateAgentBinding();
  const rebindAgent = useRebindAgent();

  // Seed the form each time the dialog opens or the binding changes.
  useEffect(() => {
    if (!open) return;
    setAgent('');
    setProfileName(
      binding && activeNames.includes(binding.profileName) ? binding.profileName : '',
    );
    setFailure(null);
    setPending(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, binding?.id]);

  function clearFeedback() {
    setFailure(null);
    setPending(null);
  }

  function buildAttempt(): PendingCommand<BindingCommandBody> | null {
    if (profileName === '') return null;
    if (!rebinding) {
      const body: AgentModelBindingCreate = { agent: agent.trim(), profileName };
      return { key: idempotencyKey(), kind: 'bind', body };
    }
    if (!binding) return null;
    if (profileName === binding.profileName) return null;
    const patch: AgentModelBindingUpdate = { profileName };
    return { key: idempotencyKey(), kind: 'rebind', targetId: binding.id, body: patch };
  }

  async function executeSave(command: PendingCommand<BindingCommandBody>) {
    if (busy) return;
    setBusy(true);
    setFailure(null);
    try {
      if (command.kind === 'bind') {
        await createBinding.mutateAsync({
          body: command.body as AgentModelBindingCreate,
          idempotencyKey: command.key,
        });
      } else {
        await rebindAgent.mutateAsync({
          id: command.targetId ?? binding?.id ?? '',
          patch: command.body as AgentModelBindingUpdate,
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
        setPending(null);
      } else if (outcome === 'forbidden') {
        setPending(null);
        if (error instanceof ApiError) onAccessRefused?.(error);
      } else {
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
    // The placeholder is not submittable: no profile chosen → no request.
    if (profileName === '') return;
    const attempt = buildAttempt();
    if (!attempt) {
      setPending(null);
      onOpenChange(false);
      return;
    }
    const command: PendingCommand<BindingCommandBody> =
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
      title={rebinding && binding ? `Rebind ${binding.agent}` : 'Bind agent'}
      description={
        rebinding && binding
          ? `Choose the active profile that ${binding.agent} resolves at runtime.`
          : 'Bind an unbound agent to an active model profile.'
      }
      testId="agent-binding-form-dialog"
    >
      <form onSubmit={handleSubmit} className="flex flex-col gap-3">
        {refusal ? (
          <RefusalBanner
            prefix="agent-binding-form-error"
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
                : new Error('The agent binding save failed.')
            }
            correlationId={correlationIdOf(retryableFailure)}
            onRetry={handleRetry}
            title="Could not save agent binding"
            testId="agent-binding-form-error-state"
          />
        ) : null}

        {rebinding && binding ? (
          <div className="flex flex-col gap-1 text-sm">
            <span className="font-medium text-foreground">Agent (immutable)</span>
            <p
              data-testid="agent-binding-form-agent-readonly"
              className="rounded-md border border-border bg-muted/40 px-2 py-1.5 text-sm text-foreground"
            >
              {binding.agent}
            </p>
          </div>
        ) : (
          <label className="flex flex-col gap-1 text-sm">
            <span className="font-medium text-foreground">Agent</span>
            <input
              data-testid="agent-binding-form-agent"
              value={agent}
              disabled={busy}
              autoComplete="off"
              onChange={(event) => {
                setAgent(event.target.value);
                clearFeedback();
              }}
              className={INPUT_CLASS}
            />
          </label>
        )}

        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium text-foreground">Active profile</span>
          <select
            data-testid="agent-binding-form-profile"
            value={profileName}
            disabled={busy}
            onChange={(event) => {
              setProfileName(event.target.value);
              clearFeedback();
            }}
            className={INPUT_CLASS}
          >
            <option value="">Select an active profile</option>
            {activeProfiles.map((profile) => (
              <option key={profile.id} value={profile.name}>
                {profile.name}
              </option>
            ))}
          </select>
        </label>

        {activeProfiles.length === 0 ? (
          <p data-testid="agent-binding-form-no-active" className="text-sm text-muted-foreground">
            No active profiles — activate a profile first.
          </p>
        ) : null}

        <div className="mt-1 flex flex-wrap items-center justify-end gap-2">
          <button
            type="button"
            data-testid="agent-binding-form-cancel"
            disabled={busy}
            onClick={() => onOpenChange(false)}
            className={SECONDARY_BUTTON_CLASS}
          >
            Cancel
          </button>
          <button
            type="submit"
            data-testid="agent-binding-form-save"
            disabled={busy || profileName === ''}
            className={PRIMARY_BUTTON_CLASS}
          >
            {busy ? 'Saving…' : rebinding ? 'Save binding' : 'Bind agent'}
          </button>
        </div>
      </form>
    </Modal>
  );
}
