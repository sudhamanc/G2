import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';
import path from 'node:path';
import process from 'node:process';
import {
  EVENT_HUB_PROXY_TARGET_ENV,
  MODEL_REGISTRY_PROXY_TARGET_ENV,
  resolveEventHubProxyTarget,
  resolveModelRegistryProxyTarget,
} from './vite.proxy';

// Dev-server-only proxies for the Studio dead-letter view (design D4) and the
// model-registry screen (design D7). The non-`VITE_` targets come from the
// environment variables above, so they never reach `import.meta.env` or the
// bundle: unset means no proxy, an invalid target stops the dev server at
// config load.
const eventHubProxyTarget = resolveEventHubProxyTarget(process.env[EVENT_HUB_PROXY_TARGET_ENV]);
const modelRegistryProxyTarget = resolveModelRegistryProxyTarget(
  process.env[MODEL_REGISTRY_PROXY_TARGET_ENV],
);

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: { '@': path.resolve(import.meta.dirname, 'src') },
  },
  // Port 5174 keeps Studio side by side with the Project Portal (5173); the
  // dev server listens on loopback only. The proxy forwards `/tmf-api/event`
  // and `/tmf-api/modelRegistryManagement` to their guarded origins with
  // request headers unchanged, and `build` carries no proxy.
  server: {
    port: 5174,
    host: '127.0.0.1',
    strictPort: true,
    proxy:
      eventHubProxyTarget || modelRegistryProxyTarget
        ? {
            ...(eventHubProxyTarget
              ? {
                  '/tmf-api/event': {
                    target: eventHubProxyTarget.origin,
                    changeOrigin: true,
                    secure: true,
                  },
                }
              : {}),
            ...(modelRegistryProxyTarget
              ? {
                  '/tmf-api/modelRegistryManagement': {
                    target: modelRegistryProxyTarget.origin,
                    changeOrigin: true,
                    secure: true,
                  },
                }
              : {}),
          }
        : undefined,
  },
  build: {
    target: 'es2022',
    reportCompressedSize: false,
    // Stable third-party code gets its own immutable chunk, so releases that
    // change only app code keep the vendor chunk cached in the browser.
    rollupOptions: {
      output: {
        manualChunks: {
          vendor: ['react', 'react-dom', '@tanstack/react-router', '@tanstack/react-query'],
          radix: ['@radix-ui/react-dialog'],
        },
      },
    },
  },
});
