import { afterEach, expect, it } from 'vitest';
import { readPortalEnv } from '@/lib/auth/config';

afterEach(() => {
  delete window.__GALAXY_CONFIG__;
});

it('takes its sign-in settings from the hosting stack and returns people to its own address', () => {
  expect(readPortalEnv({}).cognito).toBeNull();
  window.__GALAXY_CONFIG__ = { VITE_COGNITO_DOMAIN: 'https://sign-in.example', VITE_COGNITO_CLIENT_ID: 'web' };
  expect(readPortalEnv().cognito).toMatchObject({
    domain: 'https://sign-in.example',
    clientId: 'web',
    redirectUri: `${window.location.origin}/`,
  });
});
