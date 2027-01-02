/**
 * ModelRegistryScreen — Galaxy Studio `/admin/model-registry` (task 2.3;
 * design › UI › Model registry screen, › Shared admin screen state machine, ›
 * Command idempotency lifecycle, › Rendering conventions, › Test design hooks;
 * studio spec "Model registry screen lists profiles and agent bindings without
 * credentials", "Model registry screen creates and edits model profiles",
 * "Model registry screen activates and deactivates profiles with confirmation",
 * "Model registry screen tests a profile's connectivity", "Model registry
 * screen binds and rebinds agents to profiles", "Admin screens are usable only
 * by platform admins", "Admin screens show loading, empty and retryable
 * failure states", "Admin commands carry an idempotency key and apply once";
 * threat-model S1, T4, T5, T6, R3, E1, E3, E5, I1, I3, I7, I8, V-1, V-4, V-6,
 * V-11).
 *
 * - Wrapped in `<RoleGate roles={ADMIN_ROLES}>`: a gate miss renders the
 *   delivered `AccessRefused` (`access-refused`, naming `admin`) and the
 *   gated child never mounts, so zero requests are issued and no screen testid
 *   is rendered.
 * - Two sections (`model-registry-profiles` and `model-registry-bindings`), each
 *   with its own `DataTable` and read state. Read-error precedence: any 403
 *   read wins → screen `AccessRefused` (`model-registry-access-refused`) with
 *   the server reason and correlation id and the `admin` query cache removed;
 *   a non-403 failure shows `ErrorState` in that section only and Retry
 *   refetches that query alone.
 * - Profile form, binding form, confirmed activate/deactivate and the
 *   connectivity probe are wired through `ModelProfileFormDialog`,
 *   `AgentBindingDialog`, the delivered `ConfirmAction` and
 *   `useTestModelProfile` (which sends no `Idempotency-Key`).
 * - Every server-returned string is rendered as a React text child.
 */
import { useCallback, useEffect, useRef, useState, type MouseEvent } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import {
  AccessRefused,
  DataTable,
  EmptyState,
  ErrorState,
  StatusBadge,
  type ColumnDef,
} from '@galaxy/ui-kit';
import { AdminScreenFrame } from '@/components/AdminScreenFrame';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { RefusalBanner } from '@/components/RefusalBanner';
import { RoleGate } from '@/components/RoleGate';
import { classifyCommandError } from '@/features/admin-common/adminCommand';
import {
  correlationIdOf,
  isForbidden,
  type RefusalState,
} from '@/features/admin-common/adminState';
import { useDialogFocusReturn } from '@/lib/a11y/useDialogFocusReturn';
import { ApiError } from '@/lib/api/errors';
import { idempotencyKey } from '@/lib/api/clients';
import { ADMIN_ROLES } from '@/lib/roles';
import { AgentBindingDialog } from './AgentBindingDialog';
import { ModelProfileFormDialog } from './ModelProfileFormDialog';
import {
  connectivityStatusTone,
  formatTimestamp,
  formatValue,
  profileNameForId,
  profileStateTone,
} from './modelRegistryFormat';
import {
  useActivateModelProfile,
  useAgentBindings,
  useDeactivateModelProfile,
  useModelProfiles,
  useTestModelProfile,
  type AgentModelBinding,
  type ModelProfile,
  type ModelProfileTestResult,
} from './modelRegistryQueries';

const TITLE = 'Model registry';
const DESCRIPTION =
  'Manage bring-your-own-model profiles and the agent-to-profile bindings that resolve them at runtime. Secret references only — no credential value is shown or accepted.';
const NO_VALUE = '—';

const BUTTON_CLASS =
  'rounded-md border border-border bg-card px-2.5 py-1 text-xs font-medium text-foreground hover:bg-muted focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';
const PRIMARY_BUTTON_CLASS =
  'rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';
const CONFIRM_TRIGGER_CLASS =
  'rounded-md border border-border bg-card px-3 py-1.5 text-sm font-medium text-foreground hover:bg-muted disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary';
const DESTRUCTIVE_TRIGGER_CLASS =
  'rounded-md border border-danger/50 px-3 py-1.5 text-sm font-medium text-danger hover:bg-danger-bg disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-danger';

type ProfileStateAction = 'activate' | 'deactivate';

interface PendingStateAction {
  readonly profileId: string;
  readonly action: ProfileStateAction;
}

interface PendingConfirmation extends PendingStateAction {
  readonly profileName: string;
}

interface CommandRefusalState {
  readonly reason: string;
  readonly message: string;
  readonly correlationId: string | null;
}

interface TestFailureState {
  readonly profileId: string;
  readonly error: unknown;
}

function refusalFromApiError(error: ApiError): CommandRefusalState {
  return {
    reason: error.reason,
    message: error.parsed.message,
    correlationId: correlationIdOf(error),
  };
}

interface ModelRegistryContentProps {
  /** Called on any platform 403 (read or command) so the screen switches to AccessRefused. */
  onAccessRefused: (error: ApiError) => void;
}

function ModelRegistryContent({ onAccessRefused }: ModelRegistryContentProps) {
  const profilesQuery = useModelProfiles();
  const bindingsQuery = useAgentBindings();

  const activateProfile = useActivateModelProfile();
  const deactivateProfile = useDeactivateModelProfile();
  const testProfile = useTestModelProfile();

  const [profileDialogOpen, setProfileDialogOpen] = useState(false);
  const [editingProfile, setEditingProfile] = useState<ModelProfile | undefined>(undefined);
  const [bindingDialogOpen, setBindingDialogOpen] = useState(false);
  const [editingBinding, setEditingBinding] = useState<AgentModelBinding | undefined>(undefined);
  const [pendingConfirmation, setPendingConfirmation] = useState<PendingConfirmation | null>(null);

  // A11Y-1: the triggers that opened the profile form, the binding dialog and
  // the activate/deactivate confirmation; kept after close so the focus-return
  // hook can restore focus on each open -> closed transition.
  const [profileFormTrigger, setProfileFormTrigger] = useState<HTMLElement | null>(null);
  const [bindingTrigger, setBindingTrigger] = useState<HTMLElement | null>(null);
  const [confirmTrigger, setConfirmTrigger] = useState<HTMLElement | null>(null);
  useDialogFocusReturn(profileDialogOpen, profileFormTrigger);
  useDialogFocusReturn(bindingDialogOpen, bindingTrigger);
  useDialogFocusReturn(pendingConfirmation !== null, confirmTrigger);

  const [commandRefusal, setCommandRefusal] = useState<CommandRefusalState | null>(null);
  const [commandError, setCommandError] = useState<unknown>(null);
  const [pendingStateAction, setPendingStateAction] = useState<PendingStateAction | null>(null);
  // One Idempotency-Key per (profileId, action) confirmation, reused on retry.
  const stateKeysRef = useRef<Record<string, string>>({});

  const [testRefusal, setTestRefusal] = useState<CommandRefusalState | null>(null);
  const [testFailure, setTestFailure] = useState<TestFailureState | null>(null);
  const [connectivityResults, setConnectivityResults] = useState<Record<string, ModelProfileTestResult>>({});
  const [inFlightTests, setInFlightTests] = useState<Record<string, boolean>>({});

  const profiles = profilesQuery.data ?? [];
  const bindings = bindingsQuery.data ?? [];

  /* ------------------------------------------------------------------------ */
  /* Read refusal precedence: any read 403 wins the whole screen              */
  /* ------------------------------------------------------------------------ */

  const readRefusalError: ApiError | null =
    profilesQuery.error instanceof ApiError && isForbidden(profilesQuery.error)
      ? profilesQuery.error
      : bindingsQuery.error instanceof ApiError && isForbidden(bindingsQuery.error)
        ? bindingsQuery.error
        : null;
  useEffect(() => {
    if (readRefusalError) onAccessRefused(readRefusalError);
  }, [readRefusalError, onAccessRefused]);

  /* ------------------------------------------------------------------------ */
  /* Dialog and refusal handlers                                              */
  /* ------------------------------------------------------------------------ */

  function openCreateProfile(event: MouseEvent<HTMLButtonElement>) {
    setProfileFormTrigger(event.currentTarget);
    setEditingProfile(undefined);
    setProfileDialogOpen(true);
  }

  function openEditProfile(profile: ModelProfile, event: MouseEvent<HTMLButtonElement>) {
    setProfileFormTrigger(event.currentTarget);
    setEditingProfile(profile);
    setProfileDialogOpen(true);
  }

  function handleProfileDialogOpenChange(next: boolean) {
    setProfileDialogOpen(next);
    if (!next) setEditingProfile(undefined);
  }

  function openBindAgent(event: MouseEvent<HTMLButtonElement>) {
    setBindingTrigger(event.currentTarget);
    setEditingBinding(undefined);
    setBindingDialogOpen(true);
  }

  function openRebindAgent(binding: AgentModelBinding, event: MouseEvent<HTMLButtonElement>) {
    setBindingTrigger(event.currentTarget);
    setEditingBinding(binding);
    setBindingDialogOpen(true);
  }

  function handleBindingDialogOpenChange(next: boolean) {
    setBindingDialogOpen(next);
    if (!next) setEditingBinding(undefined);
  }

  function openConfirmation(
    profile: ModelProfile,
    action: ProfileStateAction,
    event: MouseEvent<HTMLButtonElement>,
  ) {
    setConfirmTrigger(event.currentTarget);
    setPendingConfirmation({ profileId: profile.id, profileName: profile.name, action });
  }

  function handleAccessRefused(error: ApiError) {
    setProfileDialogOpen(false);
    setEditingProfile(undefined);
    setBindingDialogOpen(false);
    setEditingBinding(undefined);
    setPendingConfirmation(null);
    setCommandRefusal(null);
    setCommandError(null);
    setPendingStateAction(null);
    setTestRefusal(null);
    setTestFailure(null);
    onAccessRefused(error);
  }

  /* ------------------------------------------------------------------------ */
  /* Activate / deactivate confirmation                                       */
  /* ------------------------------------------------------------------------ */

  async function executeStateChange(profileId: string, action: ProfileStateAction) {
    const keyRef = `${profileId}|${action}`;
    const key = stateKeysRef.current[keyRef] ?? idempotencyKey();
    stateKeysRef.current[keyRef] = key;
    setCommandRefusal(null);
    setCommandError(null);
    setPendingStateAction(null);
    try {
      if (action === 'activate') {
        await activateProfile.mutateAsync({ id: profileId, idempotencyKey: key });
      } else {
        await deactivateProfile.mutateAsync({ id: profileId, idempotencyKey: key });
      }
      delete stateKeysRef.current[keyRef];
      setCommandRefusal(null);
      setCommandError(null);
      setPendingStateAction(null);
    } catch (error) {
      const outcome = classifyCommandError(error);
      if (outcome === 'forbidden') {
        delete stateKeysRef.current[keyRef];
        setPendingStateAction(null);
        if (error instanceof ApiError) handleAccessRefused(error);
      } else if (outcome === 'refusal') {
        delete stateKeysRef.current[keyRef];
        setPendingStateAction(null);
        if (error instanceof ApiError) setCommandRefusal(refusalFromApiError(error));
      } else {
        // 503 / network: keep the key so Retry re-sends the same action with it.
        setPendingStateAction({ profileId, action });
        setCommandError(error);
      }
    }
  }

  /* ------------------------------------------------------------------------ */
  /* Connectivity test                                                        */
  /* ------------------------------------------------------------------------ */

  async function runConnectivityTest(profileId: string) {
    // Drop any previous result for this profile so a stale result is never
    // shown as this test's result.
    setConnectivityResults((previous) => {
      const next = { ...previous };
      delete next[profileId];
      return next;
    });
    setTestRefusal(null);
    setTestFailure(null);
    setInFlightTests((previous) => ({ ...previous, [profileId]: true }));
    try {
      const result = await testProfile.mutateAsync({ id: profileId });
      setConnectivityResults((previous) => ({ ...previous, [profileId]: result }));
    } catch (error) {
      if (error instanceof ApiError) {
        if (error.status === 403) {
          handleAccessRefused(error);
        } else if (error.status === 400 || error.status === 404) {
          setTestRefusal(refusalFromApiError(error));
        } else {
          setTestFailure({ profileId, error });
        }
      } else {
        setTestFailure({ profileId, error });
      }
    } finally {
      setInFlightTests((previous) => {
        const next = { ...previous };
        delete next[profileId];
        return next;
      });
    }
  }

  /* ------------------------------------------------------------------------ */
  /* Table columns                                                            */
  /* ------------------------------------------------------------------------ */

  const profileColumns: ColumnDef<ModelProfile>[] = [
    { header: 'Name', cellTestId: 'model-profile-name', render: (profile) => profile.name },
    {
      header: 'Provider',
      cellTestId: 'model-profile-provider',
      render: (profile) => formatValue(profile.provider),
    },
    {
      header: 'Base URL',
      cellTestId: 'model-profile-base-url',
      render: (profile) => formatValue(profile.baseUrl),
    },
    {
      header: 'Model identifier',
      cellTestId: 'model-profile-model-id',
      render: (profile) => formatValue(profile.modelId),
    },
    {
      header: 'Auth type',
      cellTestId: 'model-profile-auth-type',
      render: (profile) => formatValue(profile.authType),
    },
    {
      header: 'Secret reference',
      cellTestId: 'model-profile-secret-reference',
      render: (profile) => formatValue(profile.secretReference),
    },
    {
      header: 'Timeout (s)',
      cellTestId: 'model-profile-timeout',
      align: 'end',
      render: (profile) => formatValue(profile.timeoutSeconds),
    },
    {
      header: 'Max tokens',
      cellTestId: 'model-profile-max-tokens',
      align: 'end',
      render: (profile) => formatValue(profile.maxTokens),
    },
    {
      header: 'Fallback',
      cellTestId: 'model-profile-fallback',
      render: (profile) => formatValue(profile.fallbackProfileName),
    },
    {
      header: 'State',
      render: (profile) => (
        <StatusBadge
          status={profile.state}
          tone={profileStateTone(profile.state)}
          label={profile.state}
          testId={`model-profile-state-${profile.id}`}
        />
      ),
    },
    {
      header: 'Actions',
      render: (profile) => (
        <div className="flex flex-wrap items-center gap-1.5">
          <button
            type="button"
            data-testid={`model-profile-edit-${profile.id}`}
            aria-label={`Edit model profile ${profile.name}`}
            onClick={(event) => openEditProfile(profile, event)}
            className={BUTTON_CLASS}
          >
            Edit
          </button>
          <button
            type="button"
            data-testid={`model-profile-test-${profile.id}`}
            aria-label={`Test connectivity for ${profile.name}`}
            disabled={inFlightTests[profile.id] === true}
            onClick={() => {
              void runConnectivityTest(profile.id);
            }}
            className={BUTTON_CLASS}
          >
            Test
          </button>
          {profile.state === 'active' ? (
            <button
              type="button"
              data-testid={`model-profile-deactivate-${profile.id}`}
              onClick={(event) => openConfirmation(profile, 'deactivate', event)}
              className={DESTRUCTIVE_TRIGGER_CLASS}
            >
              Deactivate
            </button>
          ) : (
            <button
              type="button"
              data-testid={`model-profile-activate-${profile.id}`}
              onClick={(event) => openConfirmation(profile, 'activate', event)}
              className={CONFIRM_TRIGGER_CLASS}
            >
              Activate
            </button>
          )}
        </div>
      ),
    },
  ];

  const bindingColumns: ColumnDef<AgentModelBinding>[] = [
    { header: 'Agent', cellTestId: 'agent-binding-agent', render: (binding) => binding.agent },
    {
      header: 'Profile',
      cellTestId: 'agent-binding-profile',
      render: (binding) => binding.profileName,
    },
    {
      header: 'Actions',
      render: (binding) => (
        <button
          type="button"
          data-testid={`agent-binding-rebind-${binding.id}`}
          aria-label={`Rebind ${binding.agent}`}
          onClick={(event) => openRebindAgent(binding, event)}
          className={BUTTON_CLASS}
        >
          Rebind
        </button>
      ),
    },
  ];

  const hasProfiles = profiles.length > 0;
  const hasBindings = bindings.length > 0;

  const newProfileButton = (
    <button
      type="button"
      data-testid="model-registry-new-profile"
      onClick={openCreateProfile}
      className={PRIMARY_BUTTON_CLASS}
    >
      New profile
    </button>
  );

  const bindAgentButton = (
    <button
      type="button"
      data-testid="model-registry-bind-agent"
      onClick={openBindAgent}
      className={PRIMARY_BUTTON_CLASS}
    >
      Bind agent
    </button>
  );

  const connectivityEntries = Object.entries(connectivityResults).map(([profileId, result]) => ({
    profileId,
    result,
    profileName: profileNameForId(profiles, profileId) ?? profileId,
  }));

  return (
    <>
          {commandRefusal ? (
            <RefusalBanner
              prefix="model-registry-state-error"
              reason={commandRefusal.reason}
              message={commandRefusal.message}
              correlationId={commandRefusal.correlationId}
            />
          ) : null}
          {commandError !== null ? (
            <ErrorState
              error={
                commandError instanceof Error
                  ? commandError
                  : new Error('The profile state change failed.')
              }
              correlationId={correlationIdOf(commandError)}
              onRetry={() => {
                if (pendingStateAction) {
                  void executeStateChange(pendingStateAction.profileId, pendingStateAction.action);
                }
              }}
              title="Could not change the profile state"
              testId="model-registry-command-error"
            />
          ) : null}
          {testRefusal ? (
            <RefusalBanner
              prefix="model-registry-test-error"
              reason={testRefusal.reason}
              message={testRefusal.message}
              correlationId={testRefusal.correlationId}
            />
          ) : null}
          {testFailure !== null ? (
            <ErrorState
              error={
                testFailure.error instanceof Error
                  ? testFailure.error
                  : new Error('The connectivity test failed.')
              }
              correlationId={correlationIdOf(testFailure.error)}
              onRetry={() => {
                void runConnectivityTest(testFailure.profileId);
              }}
              title="Could not test connectivity"
              testId="model-registry-test-error-state"
            />
          ) : null}

          <section
            data-testid="model-registry-profiles"
            aria-labelledby="model-registry-profiles-heading"
            className="flex flex-col gap-3"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3
                id="model-registry-profiles-heading"
                className="text-sm font-semibold text-foreground"
              >
                Model profiles
              </h3>
              {hasProfiles ? newProfileButton : null}
            </div>
            <DataTable
              caption="Model profiles"
              columns={profileColumns}
              rows={profiles}
              rowKey={(profile) => profile.id}
              rowTestId="model-profile-row"
              isLoading={profilesQuery.isPending}
              error={profilesQuery.error ?? null}
              onRetry={() => {
                void profilesQuery.refetch();
              }}
              correlationId={correlationIdOf(profilesQuery.error)}
              empty={
                <EmptyState
                  testId="model-registry-profiles-empty"
                  title="No model profiles yet"
                  description="Create a profile to name the runtime configuration of a language model."
                  action={newProfileButton}
                />
              }
            />
          </section>

          <section
            data-testid="model-registry-bindings"
            aria-labelledby="model-registry-bindings-heading"
            className="flex flex-col gap-3"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3
                id="model-registry-bindings-heading"
                className="text-sm font-semibold text-foreground"
              >
                Agent model bindings
              </h3>
              {hasBindings ? bindAgentButton : null}
            </div>
            <DataTable
              caption="Agent model bindings"
              columns={bindingColumns}
              rows={bindings}
              rowKey={(binding) => binding.id}
              rowTestId="agent-binding-row"
              isLoading={bindingsQuery.isPending}
              error={bindingsQuery.error ?? null}
              onRetry={() => {
                void bindingsQuery.refetch();
              }}
              correlationId={correlationIdOf(bindingsQuery.error)}
              empty={
                <EmptyState
                  testId="model-registry-bindings-empty"
                  title="No agent bindings yet"
                  description="Bind an agent to an active profile."
                  action={bindAgentButton}
                />
              }
            />
          </section>

          {connectivityEntries.length > 0 ? (
            <section
              data-testid="model-registry-connectivity"
              aria-live="polite"
              aria-label="Connectivity test results"
              className="flex flex-col gap-2"
            >
              <h3 className="text-sm font-semibold text-foreground">Connectivity test results</h3>
              {connectivityEntries.map(({ profileId, result, profileName }) => (
                <div
                  key={profileId}
                  data-testid={`model-registry-connectivity-${profileId}`}
                  className="flex flex-col gap-1 rounded-md border border-border bg-card px-3 py-2 text-sm"
                >
                  <p>
                    <span className="font-medium text-foreground">Profile:</span>{' '}
                    <span data-testid="model-registry-connectivity-profile">{profileName}</span>
                  </p>
                  <p className="flex flex-wrap items-center gap-2">
                    <span className="font-medium text-foreground">Status:</span>
                    <StatusBadge
                      status={result.status}
                      tone={connectivityStatusTone(result.status)}
                      label={result.status}
                      testId="model-registry-connectivity-status"
                    />
                  </p>
                  <p>
                    <span className="font-medium text-foreground">Reason:</span>{' '}
                    <span data-testid="model-registry-connectivity-reason">
                      {result.status === 'unhealthy' ? formatValue(result.reason) : NO_VALUE}
                    </span>
                  </p>
                  <p>
                    <span className="font-medium text-foreground">Tested at:</span>{' '}
                    <span data-testid="model-registry-connectivity-time">
                      {formatTimestamp(result.testedAt)}
                    </span>
                  </p>
                </div>
              ))}
            </section>
          ) : null}

          {profileDialogOpen ? (
            <ModelProfileFormDialog
              open={profileDialogOpen}
              onOpenChange={handleProfileDialogOpenChange}
              profile={editingProfile}
              profiles={profiles}
              onAccessRefused={handleAccessRefused}
            />
          ) : null}
          {bindingDialogOpen ? (
            <AgentBindingDialog
              open={bindingDialogOpen}
              onOpenChange={handleBindingDialogOpenChange}
              binding={editingBinding}
              profiles={profiles}
              onAccessRefused={handleAccessRefused}
            />
          ) : null}
          {pendingConfirmation !== null ? (
            <ConfirmDialog
              open
              onOpenChange={(next) => {
                if (!next) setPendingConfirmation(null);
              }}
              title={`${pendingConfirmation.action === 'deactivate' ? 'Deactivate' : 'Activate'} profile "${pendingConfirmation.profileName}"?`}
              description={
                pendingConfirmation.action === 'deactivate'
                  ? 'A deactivated profile cannot be resolved for new agent runs. Agents bound to it fail to resolve until it is activated or rebound.'
                  : 'An active profile can be resolved for new agent runs.'
              }
              confirmLabel={
                pendingConfirmation.action === 'deactivate'
                  ? 'Deactivate profile'
                  : 'Activate profile'
              }
              destructive={pendingConfirmation.action === 'deactivate'}
              dialogTestId={`model-profile-${pendingConfirmation.action}-dialog-${pendingConfirmation.profileId}`}
              confirmTestId={`model-profile-${pendingConfirmation.action}-confirm-${pendingConfirmation.profileId}`}
              onConfirm={() =>
                executeStateChange(pendingConfirmation.profileId, pendingConfirmation.action)
              }
            />
          ) : null}
    </>
  );
}

/**
 * Screen root: wraps the frame, owns the screen-level refusal state and clears
 * the `admin` query cache on a 403. The data/content child (which holds every
 * read and command hook) is unmounted on refusal, so no observer recreates a
 * removed query and no cached admin row survives the refusal.
 */
function ModelRegistryRoot() {
  const queryClient = useQueryClient();
  const [refusal, setRefusal] = useState<RefusalState | null>(null);

  const refusalSignature = refusal ? `${refusal.reason}|${refusal.correlationId ?? ''}` : null;
  useEffect(() => {
    if (refusalSignature === null) return;
    queryClient.removeQueries({ predicate: (query) => query.queryKey[0] === 'admin' });
  }, [refusalSignature, queryClient]);

  const handleAccessRefused = useCallback((error: ApiError) => {
    setRefusal({ reason: error.reason, correlationId: correlationIdOf(error) });
  }, []);

  return (
    <AdminScreenFrame testId="model-registry-screen" title={TITLE} description={DESCRIPTION}>
      {refusal ? (
        <AccessRefused
          testId="model-registry-access-refused"
          reason={refusal.reason}
          correlationId={refusal.correlationId}
        />
      ) : (
        <ModelRegistryContent onAccessRefused={handleAccessRefused} />
      )}
    </AdminScreenFrame>
  );
}

export function ModelRegistryScreen() {
  return (
    <RoleGate roles={ADMIN_ROLES}>
      <ModelRegistryRoot />
    </RoleGate>
  );
}
