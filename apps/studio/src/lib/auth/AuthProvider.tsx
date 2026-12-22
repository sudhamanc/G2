/**
 * AuthProvider — Cognito PKCE session in React context.
 *
 * Tokens live in a module-scoped in-memory store for the session's lifetime
 * (never localStorage/sessionStorage — AGENTS.md §8.5). Silent renew refreshes
 * shortly before expiry; a failed refresh signs the user out. `cognito:groups`
 * from the ID token drives control gating (the API's Cedar 403 is the
 * enforcement).
 */
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import {
  buildAuthorizeUrl,
  challengeOf,
  decodeJwtPayload,
  exchangeCode,
  generateState,
  generateVerifier,
  pkceStore,
  refreshTokens,
  type CognitoConfig,
  type TokenSet,
} from './cognito';
import { rolesOfGroups, type Role } from '../roles';
import { readStudioEnv, type StudioEnv } from './config';
import { setAccessTokenProvider } from '../api/tokenBridge';

export interface AuthUser {
  sub: string;
  groups: string[];
  roles: Role[];
  email?: string;
}

export type AuthStatus = 'loading' | 'signedOut' | 'signedIn';

export interface AuthContextValue {
  status: AuthStatus;
  user: AuthUser | null;
  /** Current access token (in memory only) or null. */
  getAccessToken: () => string | null;
  signIn: () => Promise<void>;
  signOut: () => void;
}

const AuthContext = createContext<AuthContextValue | null>(null);

// Exported for tests (a fixed-value provider stands in for the Cognito flow).
export { AuthContext };

export interface AuthProviderProps {
  children: ReactNode;
  /** Injectable for tests; defaults to the build environment. */
  env?: StudioEnv;
  /** Injectable token endpoint transport for tests. */
  fetchImpl?: typeof fetch;
  /** Injectable redirect for tests (defaults to window.location). */
  assign?: (url: string) => void;
}

const REFRESH_AHEAD_MS = 60_000;

export function AuthProvider({ children, env, fetchImpl, assign }: AuthProviderProps) {
  const resolvedEnv = useMemo(() => env ?? readStudioEnv(), [env]);
  const [status, setStatus] = useState<AuthStatus>('loading');
  const [user, setUser] = useState<AuthUser | null>(null);
  const tokensRef = useRef<TokenSet | null>(null);
  const refreshTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const doFetch = fetchImpl ?? fetch;

  const clearSession = useCallback(() => {
    tokensRef.current = null;
    setUser(null);
    if (refreshTimerRef.current) clearTimeout(refreshTimerRef.current);
    refreshTimerRef.current = null;
  }, []);

  const scheduleRefresh = useCallback(
    (tokens: TokenSet, config: CognitoConfig) => {
      if (refreshTimerRef.current) clearTimeout(refreshTimerRef.current);
      if (!tokens.refreshToken) return;
      const delay = Math.max(tokens.expiresAt - Date.now() - REFRESH_AHEAD_MS, 5_000);
      refreshTimerRef.current = setTimeout(async () => {
        try {
          const next = await refreshTokens(config, tokens.refreshToken ?? '', doFetch);
          tokensRef.current = next;
          const claims = decodeJwtPayload(next.idToken);
          setUser(claims ? userFromClaims(claims) : null);
          scheduleRefresh(next, config);
        } catch {
          clearSession();
          setStatus('signedOut');
        }
      }, delay);
    },
    [clearSession, doFetch],
  );

  const adoptTokens = useCallback(
    (tokens: TokenSet) => {
      tokensRef.current = tokens;
      const claims = decodeJwtPayload(tokens.idToken);
      const nextUser = claims ? userFromClaims(claims) : null;
      setUser(nextUser);
      setStatus(nextUser ? 'signedIn' : 'signedOut');
      if (nextUser && resolvedEnv.cognito) scheduleRefresh(tokens, resolvedEnv.cognito);
    },
    [resolvedEnv.cognito, scheduleRefresh],
  );

  const getAccessToken = useCallback(() => tokensRef.current?.accessToken ?? null, []);

  // Register the in-memory token getter with the API client layer (built once
  // at startup) — tokens never leave memory.
  useEffect(() => {
    setAccessTokenProvider(getAccessToken);
  }, [getAccessToken]);

  // Bootstrap: handle the IdP redirect (?code) or restore the in-memory session.
  useEffect(() => {
    let cancelled = false;
    async function bootstrap() {
      const params = new URLSearchParams(window.location.search);
      const code = params.get('code');
      const state = params.get('state');
      if (code && resolvedEnv.cognito) {
        const pkce = pkceStore.take();
        if (pkce && state && pkce.state === state) {
          try {
            const tokens = await exchangeCode(resolvedEnv.cognito!, code, pkce.verifier, doFetch);
            if (!cancelled) adoptTokens(tokens);
            // Clean the URL without a reload.
            window.history.replaceState({}, '', window.location.pathname);
            return;
          } catch {
            if (!cancelled) { clearSession(); setStatus('signedOut'); }
            return;
          }
        }
      }
      if (tokensRef.current && !cancelled) {
        adoptTokens(tokensRef.current);
      } else if (!cancelled) {
        setStatus('signedOut');
      }
    }
    void bootstrap();
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const signIn = useCallback(async () => {
    if (!resolvedEnv.cognito) throw new Error('Cognito is not configured (VITE_COGNITO_DOMAIN / VITE_COGNITO_CLIENT_ID).');
    const verifier = generateVerifier();
    const state = generateState();
    pkceStore.save(verifier, state);
    const url = buildAuthorizeUrl(resolvedEnv.cognito, await challengeOf(verifier), state);
    const assignFn = assign ?? ((target: string) => { window.location.assign(target); });
    assignFn(url);
  }, [resolvedEnv.cognito, assign]);

  const signOut = useCallback(() => {
    clearSession();
    setStatus('signedOut');
  }, [clearSession]);

  const value = useMemo<AuthContextValue>(
    () => ({
      status,
      user,
      getAccessToken,
      signIn,
      signOut,
    }),
    [status, user, getAccessToken, signIn, signOut],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

function userFromClaims(claims: Record<string, unknown>): AuthUser {
  const groups = typeof claims['cognito:groups'] === 'string'
    ? (claims['cognito:groups'] as string).split(',').map((g) => g.trim()).filter(Boolean)
    : Array.isArray(claims['cognito:groups'])
      ? (claims['cognito:groups'] as unknown[]).filter((g): g is string => typeof g === 'string')
      : [];
  return {
    sub: typeof claims.sub === 'string' ? claims.sub : '',
    groups,
    roles: rolesOfGroups(groups),
    email: typeof claims.email === 'string' ? claims.email : undefined,
  };
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error('useAuth must be used inside <AuthProvider>');
  return ctx;
}

/** The caller's canonical roles from the ID token's `cognito:groups`. */
export function useRoles(): Role[] {
  const { user } = useAuth();
  return user?.roles ?? [];
}
