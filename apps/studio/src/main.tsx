/**
 * Studio entry — mounts the app. Sign-in state is handled by the session
 * gate: unauthenticated visits are redirected to the Cognito hosted UI
 * (PKCE); tokens stay in memory for the session (never localStorage —
 * AGENTS.md §8.5).
 */
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { AppProviders } from './App';
import { SessionGate } from './SessionGate';
import '@galaxy/ui-kit/theme.css';
import './app.css';

const rootEl = document.getElementById('root');
if (!rootEl) throw new Error('#root not found');
createRoot(rootEl).render(
  <StrictMode>
    <AppProviders>
      <SessionGate />
    </AppProviders>
  </StrictMode>,
);
