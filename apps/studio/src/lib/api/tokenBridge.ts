/**
 * Token bridge — lets the API client layer (built once at startup) read the
 * caller's in-memory access token from the auth layer without a circular
 * import. AuthProvider registers its getter on mount; the clients factory
 * reads it per request. Tokens never leave memory (AGENTS.md §8.5).
 */
let getAccessTokenImpl: () => string | null = () => null;

export function setAccessTokenProvider(fn: () => string | null): void {
  getAccessTokenImpl = fn;
}

export function currentAccessToken(): string | null {
  return getAccessTokenImpl();
}
