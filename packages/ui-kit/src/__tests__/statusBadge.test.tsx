import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { StatusBadge, toneForStatus } from '../StatusBadge';

describe('StatusBadge', () => {
  it('pairs tone, icon and label — never color alone', () => {
    render(<StatusBadge status="complete" testId="badge-1" />);
    const badge = screen.getByTestId('badge-1');
    expect(badge).toHaveAttribute('data-tone', 'success');
    expect(badge).toHaveTextContent('complete');
    // An icon is always rendered alongside the label.
    expect(badge.querySelector('svg')).not.toBeNull();
  });

  it('maps the workspace status vocabulary to tones', () => {
    expect(toneForStatus('open')).toBe('pending');
    expect(toneForStatus('inProgress')).toBe('info');
    expect(toneForStatus('complete')).toBe('success');
    expect(toneForStatus('overdue')).toBe('jeopardy');
    expect(toneForStatus('failed')).toBe('danger');
    expect(toneForStatus('bypassed')).toBe('cancelled');
    expect(toneForStatus('something-new')).toBe('pending');
  });

  it('accepts an explicit label and tone override', () => {
    render(<StatusBadge status="open" label="Not started" tone="jeopardy" testId="badge-2" />);
    expect(screen.getByTestId('badge-2')).toHaveTextContent('Not started');
    expect(screen.getByTestId('badge-2')).toHaveAttribute('data-tone', 'jeopardy');
  });

  it('maps the plan, job and milestone status vocabulary additively', () => {
    expect(toneForStatus('achieved')).toBe('success');
    expect(toneForStatus('running')).toBe('info');
    expect(toneForStatus('compensating')).toBe('info');
    expect(toneForStatus('rolled_over')).toBe('info');
    expect(toneForStatus('waiting')).toBe('pending');
    expect(toneForStatus('hold')).toBe('pending');
    expect(toneForStatus('partial')).toBe('danger');
    expect(toneForStatus('skipped')).toBe('cancelled');
    expect(toneForStatus('compensated')).toBe('cancelled');
    expect(toneForStatus('cancelling')).toBe('cancelled');
    expect(toneForStatus('closed')).toBe('cancelled');
  });

  it('keeps every existing status mapping and lowercases the lookup', () => {
    expect(toneForStatus('complete')).toBe('success');
    expect(toneForStatus('completed')).toBe('success');
    expect(toneForStatus('ready')).toBe('success');
    expect(toneForStatus('active')).toBe('success');
    expect(toneForStatus('inProgress')).toBe('info');
    expect(toneForStatus('in_progress')).toBe('info');
    expect(toneForStatus('in-progress')).toBe('info');
    expect(toneForStatus('open')).toBe('pending');
    expect(toneForStatus('pending')).toBe('pending');
    expect(toneForStatus('draft')).toBe('pending');
    expect(toneForStatus('acknowledged')).toBe('pending');
    expect(toneForStatus('overdue')).toBe('jeopardy');
    expect(toneForStatus('jeopardy')).toBe('jeopardy');
    expect(toneForStatus('failed')).toBe('danger');
    expect(toneForStatus('fallout')).toBe('danger');
    expect(toneForStatus('rejected')).toBe('danger');
    expect(toneForStatus('cancelled')).toBe('cancelled');
    expect(toneForStatus('canceled')).toBe('cancelled');
    expect(toneForStatus('bypassed')).toBe('cancelled');
    expect(toneForStatus('ROLLED_OVER')).toBe('info');
  });

  it('keeps the raw label and pending tone for unknown statuses', () => {
    render(<StatusBadge status="mystery-status" testId="badge-unknown" />);
    const badge = screen.getByTestId('badge-unknown');
    expect(badge).toHaveAttribute('data-tone', 'pending');
    expect(badge).toHaveTextContent('mystery-status');
    expect(badge.querySelector('svg')).not.toBeNull();
  });
});