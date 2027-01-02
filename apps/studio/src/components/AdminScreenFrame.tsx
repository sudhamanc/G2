/**
 * AdminScreenFrame — the local frame shared by the three admin screens (Role
 * definitions, Model registry, Audit trail; design › UI › File inventory,
 * › Rendering conventions). It renders the screen root `data-testid` (each
 * screen passes its own `<screen>-screen`), the visible title heading and the
 * fixed description paragraph, and hosts the screen's own loading / empty /
 * error / refusal / data slots as children.
 */
import type { ReactNode } from 'react';

export interface AdminScreenFrameProps {
  /** Visible screen title. */
  title: string;
  /** Fixed screen description copy from the design. */
  description: string;
  /** Screen-root test id, for example `role-definitions-screen`. */
  testId: string;
  /** The screen's own state slots (loading, empty, error, refusal, data). */
  children: ReactNode;
}

export function AdminScreenFrame({ title, description, testId, children }: AdminScreenFrameProps) {
  return (
    <div data-testid={testId} className="flex flex-col gap-4">
      <div>
        <h2 className="text-base font-semibold text-foreground">{title}</h2>
        <p className="text-sm text-muted-foreground">{description}</p>
      </div>
      {children}
    </div>
  );
}
