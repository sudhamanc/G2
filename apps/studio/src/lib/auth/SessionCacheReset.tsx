import { useEffect } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { useAuth } from './AuthProvider';

/**
 * Clears the in-memory TanStack Query cache when the session ends (TM-2).
 * Rendered in AppInner; a no-op while the session is loading or signed in.
 */
export function SessionCacheReset() {
  const { status } = useAuth();
  const queryClient = useQueryClient();
  useEffect(() => {
    if (status === 'signedOut') queryClient.clear();
  }, [status, queryClient]);
  return null;
}
