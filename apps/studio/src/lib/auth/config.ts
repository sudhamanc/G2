/**
 * Studio auth + API configuration from the build environment (Vite env).
 *
 *   VITE_COGNITO_DOMAIN            Cognito hosted-UI domain
 *   VITE_COGNITO_CLIENT_ID         public PKCE client
 *   VITE_COGNITO_REDIRECT_URI      defaults to window.location.origin
 *   VITE_COGNITO_SCOPES            defaults to "openid email profile"
 *   VITE_PRODUCT_CATALOG_API_BASE_URL   product-catalog API host (the TMF
 *                                   base path /tmf-api/productCatalogManagement/v5
 *                                   is appended by the client factory)
 *   VITE_SERVICE_CATALOG_API_BASE_URL   service-catalog API host
 */
import type { CognitoConfig } from './cognito';

export interface StudioEnv {
  cognito: CognitoConfig | null;
  productCatalogApiBaseUrl: string;
  serviceCatalogApiBaseUrl: string;
}

export function readStudioEnv(env: Record<string, string | undefined> = import.meta.env): StudioEnv {
  const domain = env.VITE_COGNITO_DOMAIN;
  const clientId = env.VITE_COGNITO_CLIENT_ID;
  const redirectUri = env.VITE_COGNITO_REDIRECT_URI ?? `${window.location.origin}/`;
  return {
    cognito:
      domain && clientId
        ? {
            domain,
            clientId,
            redirectUri,
            scopes: (env.VITE_COGNITO_SCOPES ?? 'openid email profile').split(' '),
          }
        : null,
    productCatalogApiBaseUrl: env.VITE_PRODUCT_CATALOG_API_BASE_URL ?? '',
    serviceCatalogApiBaseUrl: env.VITE_SERVICE_CATALOG_API_BASE_URL ?? '',
  };
}
