/**
 * StatusBadge — status display that is never conveyed by color alone:
 * every badge pairs a tone, an inline SVG icon and a text label
 * (galaxy-ui skill; WCAG 2.2 AA).
 */
import type { ReactNode } from 'react';

export type StatusTone = 'success' | 'info' | 'pending' | 'jeopardy' | 'danger' | 'cancelled';

const TONE_CLASS: Record<StatusTone, string> = {
  success: 'bg-success-bg text-success',
  info: 'bg-info-bg text-info',
  pending: 'bg-pending-bg text-pending',
  jeopardy: 'bg-jeopardy-bg text-jeopardy',
  danger: 'bg-danger-bg text-danger',
  cancelled: 'bg-cancelled-bg text-cancelled',
};

/** Deliberately color-blind-safe glyphs (distinct shapes, not just colors). */
const ICON_PATH: Record<StatusTone, ReactNode> = {
  success: <path d="M4 10.5 8 14.5 16 5.5" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" />,
  info: (
    <>
      <circle cx="10" cy="10" r="7" fill="none" stroke="currentColor" strokeWidth="2" />
      <path d="M10 7v0.2M10 10v4" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" />
    </>
  ),
  pending: <circle cx="10" cy="10" r="6" fill="none" stroke="currentColor" strokeWidth="2" strokeDasharray="2.5 2.5" />,
  jeopardy: (
    <>
      <path d="M10 3 18 17H2Z" fill="none" stroke="currentColor" strokeWidth="2" strokeLinejoin="round" />
      <path d="M10 8.5v3.2M10 14.2v0.2" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
    </>
  ),
  danger: (
    <>
      <circle cx="10" cy="10" r="7" fill="none" stroke="currentColor" strokeWidth="2" />
      <path d="M7 7l6 6M13 7l-6 6" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
    </>
  ),
  cancelled: <path d="M5 5l10 10M15 5 5 15" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" />,
};

/** Map the workspace's status vocabulary to a tone. Unknown statuses fall back to `pending`. */
export function toneForStatus(status: string): StatusTone {
  switch (status.toLowerCase()) {
    case 'complete':
    case 'completed':
    case 'ready':
    case 'active':
    case 'achieved':
      return 'success';
    case 'inprogress':
    case 'in_progress':
    case 'in-progress':
    case 'running':
    case 'compensating':
    case 'rolled_over':
      return 'info';
    case 'open':
    case 'pending':
    case 'draft':
    case 'acknowledged':
    case 'waiting':
    case 'hold':
      return 'pending';
    case 'overdue':
    case 'jeopardy':
      return 'jeopardy';
    case 'failed':
    case 'fallout':
    case 'rejected':
    case 'partial':
      return 'danger';
    case 'cancelled':
    case 'canceled':
    case 'bypassed':
    case 'skipped':
    case 'compensated':
    case 'cancelling':
    case 'closed':
      return 'cancelled';
    default:
      return 'pending';
  }
}

export interface StatusBadgeProps {
  /** Raw status value (e.g. `open`, `complete`, `overdue`). */
  status: string;
  /** Override the label; defaults to the status value. */
  label?: string;
  /** Override the tone; defaults to `toneForStatus(status)`. */
  tone?: StatusTone;
  /** Stable test hook; defaults to `status-badge`. */
  testId?: string;
  className?: string;
}

export function StatusBadge({ status, label, tone, testId = 'status-badge', className = '' }: StatusBadgeProps) {
  const resolved = tone ?? toneForStatus(status);
  const text = label ?? status;
  return (
    <span
      data-testid={testId}
      data-tone={resolved}
      className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-xs font-medium ${TONE_CLASS[resolved]} ${className}`}
    >
      <svg viewBox="0 0 20 20" width="14" height="14" aria-hidden="true" focusable="false">
        {ICON_PATH[resolved]}
      </svg>
      <span>{text}</span>
    </span>
  );
}