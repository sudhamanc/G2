/**
 * Task 2.1 — shared admin components: AdminScreenFrame (title, description,
 * screen-root test id, children slot) and RefusalBanner (role="alert" banner
 * rendering the server reason, message and correlation id as text under the
 * `<prefix>`, `<prefix>-reason`, `<prefix>-message` and `<prefix>-correlation-id`
 * test ids, never as HTML). Design › UI › File inventory, › Rendering
 * conventions, › Test design hooks; threat-model V-6, V-10.
 */
import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { AdminScreenFrame } from '@/components/AdminScreenFrame';
import { RefusalBanner } from '@/components/RefusalBanner';

describe('AdminScreenFrame', () => {
  it('renders the title heading, description paragraph, root test id and children', () => {
    const title = 'Role definitions';
    const description =
      'List, create and update role records. Assigning roles to users happens in Users and groups.';
    render(
      <AdminScreenFrame title={title} description={description} testId="role-definitions-screen">
        <p data-testid="screen-slot">Screen slot content</p>
      </AdminScreenFrame>,
    );

    const frame = screen.getByTestId('role-definitions-screen');
    expect(frame).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: title })).toBeInTheDocument();
    expect(screen.getByText(description)).toBeInTheDocument();
    expect(screen.getByTestId('screen-slot')).toBeInTheDocument();
    expect(frame).toContainElement(screen.getByTestId('screen-slot'));
  });

  it('renders the title and description as text even when the text is markup-shaped', () => {
    const title = '<img src=x onerror="alert(1)">';
    const description = '<script>alert("x")</script>';
    render(
      <AdminScreenFrame title={title} description={description} testId="audit-trail-screen">
        <span>ok</span>
      </AdminScreenFrame>,
    );

    const frame = screen.getByTestId('audit-trail-screen');
    expect(frame.querySelector('img')).toBeNull();
    expect(frame.querySelector('script')).toBeNull();
    expect(screen.getByRole('heading', { name: title })).toBeInTheDocument();
    expect(screen.getByText(description)).toBeInTheDocument();
  });
});

describe('RefusalBanner', () => {
  it('renders role="alert" with the server reason, message and correlation id under the prefix test ids', () => {
    const serverReason = 'Conflict';
    const serverMessage = "A role named 'billingOfficer' already exists.";
    const serverCorrelationId = 'corr-29f1-4b2a';

    render(
      <RefusalBanner
        prefix="role-form-error"
        reason={serverReason}
        message={serverMessage}
        correlationId={serverCorrelationId}
      />,
    );

    const banner = screen.getByRole('alert');
    expect(banner).toHaveAttribute('data-testid', 'role-form-error');
    expect(screen.getByTestId('role-form-error')).toBe(banner);
    expect(screen.getByTestId('role-form-error-reason')).toHaveTextContent(serverReason);
    expect(screen.getByTestId('role-form-error-message')).toHaveTextContent(serverMessage);
    expect(screen.getByTestId('role-form-error-correlation-id')).toHaveTextContent(serverCorrelationId);
  });

  it('renders a markup-shaped server string as text with no HTML injection', () => {
    const hostile = '<img src=x onerror="alert(1)">';
    render(
      <RefusalBanner
        prefix="model-profile-form-error"
        reason={hostile}
        message={hostile}
        correlationId={hostile}
      />,
    );

    const banner = screen.getByTestId('model-profile-form-error');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(banner.querySelector('img')).toBeNull();
    expect(screen.getByTestId('model-profile-form-error-reason').textContent).toBe(hostile);
    expect(screen.getByTestId('model-profile-form-error-message').textContent).toBe(hostile);
    expect(screen.getByTestId('model-profile-form-error-correlation-id').textContent).toBe(hostile);
  });

  it('omits the correlation id line when the server response carried none', () => {
    render(
      <RefusalBanner
        prefix="agent-binding-form-error"
        reason="InvalidInput"
        message="profile 'fast' was not found"
        correlationId={null}
      />,
    );

    expect(screen.getByTestId('agent-binding-form-error-reason')).toHaveTextContent('InvalidInput');
    expect(screen.getByTestId('agent-binding-form-error-message')).toHaveTextContent(
      "profile 'fast' was not found",
    );
    expect(screen.queryByTestId('agent-binding-form-error-correlation-id')).not.toBeInTheDocument();
  });
});
