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
});