import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { EmptyState } from '../EmptyState';
import { ErrorState } from '../ErrorState';
import { AgentChatPanel } from '../AgentChatPanel';

describe('EmptyState', () => {
  it('renders title, description and an action slot', () => {
    render(<EmptyState title="Queue is clear" description="Every project has an owner." action={<button>Refresh</button>} />);
    expect(screen.getByTestId('empty-state')).toHaveTextContent('Queue is clear');
    expect(screen.getByRole('button', { name: 'Refresh' })).toBeInTheDocument();
  });
});

describe('ErrorState', () => {
  it('renders the message, correlation id and retry', () => {
    render(<ErrorState error={new Error('DSQL timeout')} onRetry={() => {}} correlationId="abc-123" />);
    expect(screen.getByRole('alert')).toHaveTextContent('DSQL timeout');
    expect(screen.getByTestId('error-correlation-id')).toHaveTextContent('abc-123');
    expect(screen.getByTestId('error-retry')).toBeInTheDocument();
  });

  it('falls back to a generic message for null errors', () => {
    render(<ErrorState error={null} />);
    expect(screen.getByRole('alert')).toHaveTextContent('unexpected error');
  });
});

describe('AgentChatPanel', () => {
  it('renders the stub and marks chat unavailable', () => {
    render(<AgentChatPanel projectId="proj-1" />);
    expect(screen.getByTestId('agent-chat-panel')).toBeInTheDocument();
    expect(screen.getByTestId('agent-chat-unavailable')).toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: 'Message the project-status agent' })).toBeDisabled();
  });
});