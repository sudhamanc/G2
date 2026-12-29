import { describe, expect, it } from 'vitest';
import { createGalaxyClients } from '@/lib/api/clients';
import { ApiError, errorMessage } from '@/lib/api/errors';

const ASSIGN = '/tmf-api/projectManagement/v5/customerProject/{id}/assign';

function clients(status: number, body: unknown) {
  const sent: Request[] = [];
  const { pm } = createGalaxyClients({
    apiBaseUrl: 'https://api.example.test',
    getAccessToken: () => 'token-1',
    // Build the request as a browser would, so replaced headers are really lost.
    fetchImpl: async (input, init) => {
      sent.push(new Request(input, init));
      return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
    },
  });
  const assign = () =>
    pm.POST(ASSIGN, {
      params: { path: { id: 'p-1' }, header: { 'Idempotency-Key': 'key-1' } },
      body: { targetOwner: 'pm-1' },
    });
  return { sent, assign };
}

describe('Portal API client', () => {
  it('sends a command with its idempotency key, content type, token and body', async () => {
    const { sent, assign } = clients(200, { id: 'p-1' });
    await assign();
    const [request] = sent;
    expect(request?.headers.get('Idempotency-Key')).toBe('key-1');
    expect(request?.headers.get('Content-Type')).toContain('application/json');
    expect(request?.headers.get('Authorization')).toBe('Bearer token-1');
    expect(request?.headers.get('X-Correlation-Id')).toBeTruthy();
    expect(await request?.json()).toEqual({ targetOwner: 'pm-1' });
  });

  it.each([
    [400, 'InvalidTarget', /not an active project manager/],
    [409, 'AlreadyClaimed', /already claimed/],
    [400, 'SomethingElse', /400: SomethingElse/],
  ])('explains a %i %s refusal that has no message', async (status, reason, expected) => {
    const { assign } = clients(status, { code: String(status), reason, status: String(status) });
    const error = await assign().catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(errorMessage(error)).toMatch(expected);
  });
});
