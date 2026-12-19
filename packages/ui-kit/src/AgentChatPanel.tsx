/**
 * AgentChatPanel — the project-status agent chat surface.
 * Stub in this change: the agent runtime (`agents/project-status`) lands with
 * the `ai-agents` work; the panel renders the chat shell and marks itself
 * unavailable until then (design › UI: "unchanged, but it now answers
 * follow-up/overdue questions via the new tools").
 */
export interface AgentChatPanelProps {
  /** Project the chat is scoped to, when opened from a project view. */
  projectId?: string;
  testId?: string;
}

export function AgentChatPanel({ projectId, testId = 'agent-chat-panel' }: AgentChatPanelProps) {
  return (
    <section
      data-testid={testId}
      aria-label="Project-status agent chat"
      className="flex flex-col gap-2 rounded-lg border border-border bg-card p-4"
    >
      <h3 className="text-sm font-semibold text-foreground">Project-status agent</h3>
      <p className="text-sm text-muted-foreground">
        Ask what you need to act on and what is overdue — answers are scoped to your role.
        {projectId ? ` Scoped to project ${projectId}.` : ''}
      </p>
      <p data-testid="agent-chat-unavailable" className="text-xs text-muted-foreground">
        Chat is unavailable until the agent runtime is deployed.
      </p>
      <textarea
        aria-label="Message the project-status agent"
        disabled
        placeholder="Chat unavailable — agent runtime not deployed yet"
        className="mt-1 w-full rounded-md border border-border bg-muted px-2 py-1.5 text-sm text-muted-foreground"
        rows={3}
      />
    </section>
  );
}