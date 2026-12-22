/**
 * Cognito OAuth2 Authorization Code + PKCE client.
 *
 * Tokens are kept IN MEMORY ONLY (never localStorage — AGENTS.md §8.5).
 * The only sessionStorage use is the transient PKCE verifier + state
 * (anti-CSRF, not tokens), which must survive the IdP redirect; this is the
 * standard oidc-client pattern and carries no credential.
 */

export interface CognitoConfig {
  /** e.g. https://xxx.auth.us-east-2.amazoncognito.com */
  domain: string;
  clientId: string;
  redirectUri: string;
  scopes: string[];
}

export interface TokenSet {
  accessToken: string;
  idToken: string;
  refreshToken: string | null;
  /** epoch ms */
  expiresAt: number;
}

const VERIFIER_KEY = 'galaxy.studio.pkce.verifier';
const STATE_KEY = 'galaxy.studio.pkce.state';

function base64Url(bytes: Uint8Array): string {
  let binary = '';
  for (const b of bytes) binary += String.fromCharCode(b);
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

/** Random URL-safe verifier (43–128 chars per RFC 7636). */
export function generateVerifier(): string {
  const bytes = new Uint8Array(48);
  crypto.getRandomValues(bytes);
  return base64Url(bytes);
}

/** S256 challenge of a verifier. */
export async function challengeOf(verifier: string): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier));
  return base64Url(new Uint8Array(digest));
}

export function generateState(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return base64Url(bytes);
}

export function buildAuthorizeUrl(config: CognitoConfig, codeChallenge: string, state: string): string {
  const params = new URLSearchParams({
    response_type: 'code',
    client_id: config.clientId,
    redirect_uri: config.redirectUri,
    scope: config.scopes.join(' '),
    code_challenge_method: 'S256',
    code_challenge: codeChallenge,
    state,
  });
  return `${config.domain}/oauth2/authorize?${params.toString()}`;
}

export interface TokenResponse {
  access_token: string;
  id_token: string;
  refresh_token?: string;
  expires_in: number;
  token_type: string;
}

/** Exchange the authorization code for tokens (PKCE verifier from sessionStorage). */
export async function exchangeCode(config: CognitoConfig, code: string, verifier: string, fetchImpl: typeof fetch = fetch): Promise<TokenSet> {
  const body = new URLSearchParams({
    grant_type: 'authorization_code',
    client_id: config.clientId,
    code,
    redirect_uri: config.redirectUri,
    code_verifier: verifier,
  });
  const res = await fetchImpl(`${config.domain}/oauth2/token`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body,
  });
  if (!res.ok) throw new Error(`Token exchange failed (${res.status})`);
  const json = (await res.json()) as TokenResponse;
  return {
    accessToken: json.access_token,
    idToken: json.id_token,
    refreshToken: json.refresh_token ?? null,
    expiresAt: Date.now() + json.expires_in * 1000,
  };
}

/** Silent renew via the refresh token (still in memory). */
export async function refreshTokens(config: CognitoConfig, refreshToken: string, fetchImpl: typeof fetch = fetch): Promise<TokenSet> {
  const body = new URLSearchParams({
    grant_type: 'refresh_token',
    client_id: config.clientId,
    refresh_token: refreshToken,
  });
  const res = await fetchImpl(`${config.domain}/oauth2/token`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body,
  });
  if (!res.ok) throw new Error(`Token refresh failed (${res.status})`);
  const json = (await res.json()) as TokenResponse;
  return {
    accessToken: json.access_token,
    idToken: json.id_token,
    refreshToken: json.refresh_token ?? refreshToken,
    expiresAt: Date.now() + json.expires_in * 1000,
  };
}

/** Decode a JWT payload WITHOUT verification (client-side claims read only —
 *  the API verifies signatures; groups here drive UI affordances, never access). */
export function decodeJwtPayload(token: string): Record<string, unknown> | null {
  try {
    const part = token.split('.')[1];
    if (!part) return null;
    const padded = part.replace(/-/g, '+').replace(/_/g, '/');
    const json = atob(padded.padEnd(Math.ceil(padded.length / 4) * 4, '='));
    return JSON.parse(json) as Record<string, unknown>;
  } catch {
    return null;
  }
}

/** Transient PKCE state (verifier + state) — sessionStorage, never tokens. */
export const pkceStore = {
  save(verifier: string, state: string): void {
    sessionStorage.setItem(VERIFIER_KEY, verifier);
    sessionStorage.setItem(STATE_KEY, state);
  },
  take(): { verifier: string; state: string } | null {
    const verifier = sessionStorage.getItem(VERIFIER_KEY);
    const state = sessionStorage.getItem(STATE_KEY);
    if (!verifier || !state) return null;
    sessionStorage.removeItem(VERIFIER_KEY);
    sessionStorage.removeItem(STATE_KEY);
    return { verifier, state };
  },
};
