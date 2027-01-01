/**
 * Task 5.2 — refusal notice and typed TMF error parsing.
 *
 * Verifies: `parseTmfError` prefers the API's `message` (naming the target and
 * the failing condition) over the `REASON_MESSAGES` fallback, keeps the
 * fallback for a message-less response, and the fallback covers the new
 * refusal reasons; `toRefusal` normalizes an `ApiError`, a parsed TMF error and
 * a plain thrown error into one typed refusal; `RefusalNotice` renders the
 * message, the reason and the correlation id (never a bare status), renders a
 * 403 as the access-refused variant, renders server text only as React text
 * nodes (no `dangerouslySetInnerHTML`) and is axe-clean (WCAG 2.2 AA).
 */
import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import axe from 'axe-core';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { ApiError, parseTmfError, toRefusal } from '@/lib/api/errors';
import { RefusalNotice } from '@/components/RefusalNotice';

/** Accessibility gate (galaxy-ui skill: "Test with axe in component tests"). */
async function expectNoViolations(container: HTMLElement) {
  const results = await axe.run(container, {
    runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] },
  });
  expect(results.violations.map((v) => `${v.id}: ${v.description}`)).toEqual([]);
}

function apiError(status: number, body: Record<string, unknown>, correlationId: string | null = null): ApiError {
  return new ApiError(parseTmfError(status, body, correlationId));
}

const COVERAGE_REFUSAL = "User 'pm-3' does not cover customer 'c-1'";
const GROUP_MEMBER_REFUSAL = "User 'pm-3' is not a member of user group 'Connectivity PMs'";

describe('portal__assignment_refusals__tmf_error_parsing', () => {
  it('prefers the API message naming the target and failing condition over the reason fallback', () => {
    const parsed = parseTmfError(
      400,
      { code: '400', reason: 'InvalidTarget', message: COVERAGE_REFUSAL, status: '400' },
      'corr-1',
    );
    expect(parsed.status).toBe(400);
    expect(parsed.code).toBe('400');
    expect(parsed.reason).toBe('InvalidTarget');
    expect(parsed.message).toBe(COVERAGE_REFUSAL);
    expect(parsed.correlationId).toBe('corr-1');
    // The fallback wording is not substituted for the API's message.
    expect(parsed.message).not.toMatch(/not an active project manager/);
  });

  it('keeps the reason fallback only for a message-less response', () => {
    expect(parseTmfError(400, { code: '400', reason: 'InvalidTarget' }, null).message).toBe(
      "That user is not an active project manager for this project's customer.",
    );
    expect(parseTmfError(409, { code: '409', reason: 'AlreadyClaimed' }, null).message).toBe(
      'Someone else has already claimed this project.',
    );
    expect(parseTmfError(403, { code: '403', reason: 'Forbidden' }, null).message).toBe(
      'Access denied by policy.',
    );
    expect(parseTmfError(409, { code: '409', reason: 'GroupOwnsProjects' }, null).message).toBe(
      'This user group owns projects and cannot be deleted.',
    );
    expect(parseTmfError(409, { code: '409', reason: 'StateConflict' }, null).message).toBe(
      'The assignment changed concurrently; please try again.',
    );
    // A whitespace-only message is treated as absent.
    expect(parseTmfError(400, { code: '400', reason: 'InvalidTarget', message: '   ' }, null).message).toBe(
      "That user is not an active project manager for this project's customer.",
    );
  });

  it('normalizes an ApiError, a parsed TMF error and a plain thrown error into one typed refusal', () => {
    expect(toRefusal(null)).toBeNull();
    expect(toRefusal(undefined)).toBeNull();

    const refusal = toRefusal(
      apiError(403, { code: '403', reason: 'Forbidden', message: 'Access denied by policy' }, 'corr-5'),
    );
    expect(refusal).toMatchObject({
      status: 403,
      message: 'Access denied by policy',
      reason: 'Forbidden',
      correlationId: 'corr-5',
      accessRefused: true,
    });

    const parsed = parseTmfError(400, { code: '400', reason: 'InvalidTarget', message: COVERAGE_REFUSAL }, 'corr-2');
    expect(toRefusal(parsed)).toMatchObject({
      status: 400,
      message: COVERAGE_REFUSAL,
      reason: 'InvalidTarget',
      correlationId: 'corr-2',
      accessRefused: false,
    });

    expect(toRefusal(new Error('Network down'))).toMatchObject({
      status: null,
      message: 'Network down',
      reason: null,
      correlationId: null,
      accessRefused: false,
    });
  });
});

describe('portal__assignment_refusals__notice', () => {
  it('renders the message, reason and correlation id, never a bare status', () => {
    const error = apiError(
      400,
      { code: '400', reason: 'InvalidTarget', message: COVERAGE_REFUSAL, status: '400' },
      'corr-1',
    );
    render(<RefusalNotice error={error} />);
    const root = screen.getByTestId('refusal-notice');
    expect(root).toHaveAttribute('role', 'alert');
    expect(root).toHaveAttribute('data-variant', 'refusal');
    expect(screen.getByTestId('refusal-message')).toHaveTextContent(COVERAGE_REFUSAL);
    expect(screen.getByTestId('refusal-reason')).toHaveTextContent('InvalidTarget');
    expect(screen.getByTestId('refusal-correlation-id')).toHaveTextContent('corr-1');
    expect(root).toHaveTextContent('Action refused');
    expect(root).not.toHaveTextContent('Request failed (400');
  });

  it('renders a group-assign refusal message naming the target and the group verbatim', () => {
    const error = apiError(
      403,
      { code: '403', reason: 'Forbidden', message: GROUP_MEMBER_REFUSAL, status: '403' },
      'corr-2',
    );
    render(<RefusalNotice error={error} />);
    expect(screen.getByTestId('refusal-message')).toHaveTextContent(GROUP_MEMBER_REFUSAL);
    expect(screen.getByTestId('refusal-reason')).toHaveTextContent('Forbidden');
    expect(screen.getByTestId('refusal-correlation-id')).toHaveTextContent('corr-2');
  });

  it('renders a 403 as the access-refused variant with reason and correlation id', () => {
    const error = apiError(
      403,
      { code: '403', reason: 'Forbidden', message: 'Access denied by policy', status: '403' },
      'corr-5',
    );
    render(<RefusalNotice error={error} />);
    const root = screen.getByTestId('refusal-notice');
    expect(root).toHaveAttribute('data-variant', 'access-refused');
    expect(root).toHaveTextContent('Access refused');
    expect(screen.getByTestId('refusal-message')).toHaveTextContent('Access denied by policy');
    expect(screen.getByTestId('refusal-reason')).toHaveTextContent('Forbidden');
    expect(screen.getByTestId('refusal-correlation-id')).toHaveTextContent('corr-5');
  });

  it('renders nothing when no error is supplied', () => {
    const { container } = render(<RefusalNotice error={null} />);
    expect(container).toBeEmptyDOMElement();
  });

  it('renders a non-TMF thrown error message with no reason or correlation id', () => {
    render(<RefusalNotice error={new Error('Network down')} />);
    expect(screen.getByTestId('refusal-message')).toHaveTextContent('Network down');
    expect(screen.queryByTestId('refusal-reason')).not.toBeInTheDocument();
    expect(screen.queryByTestId('refusal-correlation-id')).not.toBeInTheDocument();
  });

  it('renders server text as a React text node (no dangerouslySetInnerHTML)', () => {
    const payload = '<img src=x onerror=alert(1)>';
    const error = apiError(
      400,
      { code: '400', reason: 'InvalidTarget', message: payload, status: '400' },
      'corr-9',
    );
    const { container } = render(<RefusalNotice error={error} />);
    expect(screen.getByTestId('refusal-message').textContent).toBe(payload);
    expect(container.querySelector('img')).toBeNull();

    for (const file of ['components/RefusalNotice.tsx', 'lib/api/errors.ts']) {
      const source = readFileSync(path.resolve(import.meta.dirname, `../${file}`), 'utf8');
      expect(source, `raw HTML injection in ${file}`).not.toContain('dangerouslySetInnerHTML');
    }
  });

  it('is axe-clean for a 400 refusal and a 403 access-refused variant', async () => {
    const { container, unmount } = render(
      <RefusalNotice
        error={apiError(
          400,
          { code: '400', reason: 'InvalidTarget', message: COVERAGE_REFUSAL, status: '400' },
          'corr-1',
        )}
      />,
    );
    await expectNoViolations(container);
    unmount();

    const { container: refused } = render(
      <RefusalNotice
        error={apiError(
          403,
          { code: '403', reason: 'Forbidden', message: 'Access denied by policy', status: '403' },
          'corr-5',
        )}
      />,
    );
    await expectNoViolations(refused);
  });
});
