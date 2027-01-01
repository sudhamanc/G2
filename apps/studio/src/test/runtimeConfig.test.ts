import { afterEach, expect, it } from 'vitest';
import { readStudioEnv } from '@/lib/auth/config';

afterEach(() => {
  delete window.__GALAXY_CONFIG__;
});

it('takes its sign-in settings from the hosting stack and returns people to its own address', () => {
  expect(readStudioEnv({}).cognito).toBeNull();
  window.__GALAXY_CONFIG__ = { VITE_COGNITO_DOMAIN: 'https://sign-in.example', VITE_COGNITO_CLIENT_ID: 'web' };
  expect(readStudioEnv().cognito).toMatchObject({
    domain: 'https://sign-in.example',
    clientId: 'web',
    redirectUri: `${window.location.origin}/`,
  });
});

it('defaults the identity-access API base to same-origin and reads the runtime-config override', () => {
  expect(readStudioEnv({}).identityAccessApiBaseUrl).toBe('');
  expect(readStudioEnv({ VITE_IDENTITY_ACCESS_API_BASE_URL: 'https://identity.example.test' }).identityAccessApiBaseUrl).toBe(
    'https://identity.example.test',
  );
  window.__GALAXY_CONFIG__ = { VITE_IDENTITY_ACCESS_API_BASE_URL: '/' };
  expect(readStudioEnv().identityAccessApiBaseUrl).toBe('/');
});
