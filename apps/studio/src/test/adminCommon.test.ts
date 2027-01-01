/**
 * Unit tests for the shared admin-common modules (task 1.4): admin query keys,
 * list-state/refusal helpers, response guards and command-error classification.
 * Design › UI › Service and query layer, › Shared admin screen state machine,
 * › Command idempotency lifecycle, › Response guards.
 */
import { describe, expect, it } from 'vitest';
import {
  ADMIN_LIST_LIMIT,
  EMPTY_AUDIT_FILTERS,
  adminQueryKeys,
  type PlatformAuditFilters,
} from '@/features/admin-common/adminQueryKeys';
import {
  correlationIdOf,
  isForbidden,
  listState,
  type AdminListState,
  type RefusalState,
} from '@/features/admin-common/adminState';
import { expectList, expectRecord } from '@/features/admin-common/adminResponse';
import { classifyCommandError, type PendingCommand } from '@/features/admin-common/adminCommand';
import { ApiError, parseTmfError } from '@/lib/api/errors';

function apiError(status: number, reason: string, correlationId: string | null = null): ApiError {
  return new ApiError(
    parseTmfError(status, { code: 'TestError', reason, message: `${reason} message` }, correlationId),
  );
}

describe('adminQueryKeys', () => {
  it('fixes the admin list limit at 200', () => {
    expect(ADMIN_LIST_LIMIT).toBe(200);
  });

  it('starts EMPTY_AUDIT_FILTERS with every filter empty', () => {
    expect(EMPTY_AUDIT_FILTERS).toEqual({
      actor: '',
      action: '',
      outcome: '',
      createdFrom: '',
      createdTo: '',
    });
  });

  it('places every query key under the admin prefix and never under the delivered identity prefix', () => {
    const keys = [
      adminQueryKeys.roles,
      adminQueryKeys.platformAudit(EMPTY_AUDIT_FILTERS),
      adminQueryKeys.auditEntry('e-1'),
      adminQueryKeys.modelProfiles,
      adminQueryKeys.agentBindings,
      adminQueryKeys.registryAudit,
    ];
    for (const key of keys) {
      expect(key[0]).toBe('admin');
      expect(key[0]).not.toBe('identity');
    }
  });

  it('builds the exact documented keys', () => {
    expect(adminQueryKeys.roles).toEqual(['admin', 'identity', 'roleList']);
    expect(adminQueryKeys.platformAudit(EMPTY_AUDIT_FILTERS)).toEqual([
      'admin',
      'identity',
      'auditEntryList',
      EMPTY_AUDIT_FILTERS,
    ]);
    expect(adminQueryKeys.auditEntry('e-2')).toEqual(['admin', 'identity', 'auditEntry', 'e-2']);
    expect(adminQueryKeys.modelProfiles).toEqual(['admin', 'modelRegistry', 'modelProfileList']);
    expect(adminQueryKeys.agentBindings).toEqual([
      'admin',
      'modelRegistry',
      'agentModelBindingList',
    ]);
    expect(adminQueryKeys.registryAudit).toEqual([
      'admin',
      'modelRegistry',
      'registryAuditEntryList',
    ]);
  });

  it('keeps distinct filter sets on distinct platform-audit keys', () => {
    const empty = adminQueryKeys.platformAudit(EMPTY_AUDIT_FILTERS);
    const denied: PlatformAuditFilters = { ...EMPTY_AUDIT_FILTERS, outcome: 'denied' };
    const byActor: PlatformAuditFilters = { ...EMPTY_AUDIT_FILTERS, actor: 'pm-1' };
    expect(adminQueryKeys.platformAudit(denied)).not.toEqual(empty);
    expect(adminQueryKeys.platformAudit(byActor)).not.toEqual(empty);
    expect(adminQueryKeys.platformAudit(denied)).not.toEqual(adminQueryKeys.platformAudit(byActor));
  });

  it('keeps every admin key distinct from the others', () => {
    const serialized = [
      adminQueryKeys.roles,
      adminQueryKeys.platformAudit(EMPTY_AUDIT_FILTERS),
      adminQueryKeys.auditEntry('e-1'),
      adminQueryKeys.modelProfiles,
      adminQueryKeys.agentBindings,
      adminQueryKeys.registryAudit,
    ].map((key) => JSON.stringify(key));
    expect(new Set(serialized).size).toBe(serialized.length);
  });
});

describe('adminState', () => {
  const loading = { isPending: true, error: null, data: undefined };

  it('checks error before loading before empty', () => {
    const errorWhilePending: AdminListState = listState({
      isPending: true,
      error: apiError(503, 'ServiceUnavailable', 'corr-9'),
      data: undefined,
    });
    expect(errorWhilePending).toBe('error');

    const errorWithEmptyData: AdminListState = listState({
      isPending: false,
      error: apiError(503, 'ServiceUnavailable', 'corr-9'),
      data: [],
    });
    expect(errorWithEmptyData).toBe('error');
  });

  it('reports loading while the read is pending', () => {
    expect(listState(loading)).toBe('loading');
  });

  it('reports empty only when a successful read returned no rows', () => {
    expect(listState({ isPending: false, error: null, data: [] })).toBe('empty');
    expect(listState({ isPending: false, error: null, data: null })).toBe('empty');
    expect(listState({ isPending: false, error: null, data: undefined })).toBe('empty');
  });

  it('reports data when a successful read returned rows', () => {
    expect(listState({ isPending: false, error: null, data: [{ id: 'admin' }] })).toBe('data');
  });

  it('treats only an ApiError with status 403 as forbidden', () => {
    expect(isForbidden(apiError(403, 'Forbidden', 'corr-3'))).toBe(true);
    expect(isForbidden(apiError(503, 'ServiceUnavailable'))).toBe(false);
    expect(isForbidden(apiError(400, 'InvalidInput'))).toBe(false);
    expect(isForbidden(new Error('Forbidden'))).toBe(false);
    expect(isForbidden(null)).toBe(false);
    expect(isForbidden(undefined)).toBe(false);
  });

  it('reads the correlation id from an ApiError and returns null otherwise', () => {
    expect(correlationIdOf(apiError(503, 'ServiceUnavailable', 'corr-9'))).toBe('corr-9');
    expect(correlationIdOf(apiError(503, 'ServiceUnavailable', null))).toBeNull();
    expect(correlationIdOf(new TypeError('Failed to fetch'))).toBeNull();
    expect(correlationIdOf(null)).toBeNull();
  });

  it('carries a refusal reason and optional correlation id', () => {
    const refusal: RefusalState = { reason: 'Forbidden', correlationId: 'corr-3' };
    expect(refusal.reason).toBe('Forbidden');
    expect(refusal.correlationId).toBe('corr-3');
  });
});

describe('adminResponse guards', () => {
  it('returns a JSON array as the list', () => {
    const rows = [{ id: 'e-1' }, { id: 'e-2' }];
    expect(expectList<{ id: string }>(rows, 'identity-access role')).toBe(rows);
    expect(expectList<{ id: string }>([], 'identity-access role')).toEqual([]);
  });

  it('rejects a non-array success as a retryable error naming the interface and the local-proxy path', () => {
    const html = '<!doctype html><html><body>Galaxy Studio</body></html>';
    for (const data of [html, { items: [] }, null, undefined, 42]) {
      let thrown: unknown;
      try {
        expectList(data, 'model-registry modelProfile');
      } catch (err) {
        thrown = err;
      }
      expect(thrown).toBeInstanceOf(Error);
      const message = (thrown as Error).message;
      expect(message).toContain('model-registry modelProfile');
      expect(message).toContain('not a JSON array');
      expect(message).toContain('dev proxy');
      expect(correlationIdOf(thrown)).toBeNull();
    }
  });

  it('returns a JSON record with a string id', () => {
    const entry = { id: 'e-2', action: 'assignment.create' };
    expect(expectRecord<{ id: string; action: string }>(entry, 'identity-access auditEntry')).toBe(entry);
  });

  it('rejects a non-record success naming the interface', () => {
    const cases: unknown[] = [
      '<!doctype html><html></html>',
      null,
      [{ id: 'e-2' }],
      { href: '/auditEntry/e-2' },
      { id: 7 },
    ];
    for (const data of cases) {
      let thrown: unknown;
      try {
        expectRecord(data, 'identity-access auditEntry');
      } catch (err) {
        thrown = err;
      }
      expect(thrown).toBeInstanceOf(Error);
      const message = (thrown as Error).message;
      expect(message).toContain('identity-access auditEntry');
      expect(message).toContain('not a JSON object');
      expect(correlationIdOf(thrown)).toBeNull();
    }
  });
});

describe('adminCommand', () => {
  it('classifies 403 as forbidden', () => {
    expect(classifyCommandError(apiError(403, 'Forbidden', 'corr-5'))).toBe('forbidden');
  });

  it('classifies 400 and 409 as refusal', () => {
    expect(classifyCommandError(apiError(400, 'InvalidInput', 'corr-3'))).toBe('refusal');
    expect(classifyCommandError(apiError(409, 'Conflict', 'corr-2'))).toBe('refusal');
  });

  it('classifies 503, other statuses, network failures and unknown errors as retryable', () => {
    expect(classifyCommandError(apiError(503, 'ServiceUnavailable', 'corr-9'))).toBe('retryable');
    expect(classifyCommandError(apiError(500, 'InternalError'))).toBe('retryable');
    expect(classifyCommandError(apiError(401, 'Unauthorized'))).toBe('retryable');
    expect(classifyCommandError(apiError(404, 'NotFound'))).toBe('retryable');
    expect(classifyCommandError(new TypeError('Failed to fetch'))).toBe('retryable');
    expect(classifyCommandError(new Error('not json'))).toBe('retryable');
    expect(classifyCommandError(null)).toBe('retryable');
    expect(classifyCommandError('boom')).toBe('retryable');
  });

  it('holds one key, a kind, an optional target id and the body for a pending command', () => {
    const command: PendingCommand<{ name: string }> = {
      key: 'key-1',
      kind: 'create',
      body: { name: 'billingClerk' },
    };
    expect(command.key).toBe('key-1');
    expect(command.kind).toBe('create');
    expect(command.targetId).toBeUndefined();
    expect(command.body).toEqual({ name: 'billingClerk' });
    const rebind: PendingCommand<{ profileName: string }> = {
      key: 'key-2',
      kind: 'rebind',
      targetId: 'binding-1',
      body: { profileName: 'fast' },
    };
    expect(rebind.targetId).toBe('binding-1');
  });
});
