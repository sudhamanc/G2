import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';
import path from 'node:path';
import process from 'node:process';
import { EVENT_HUB_PROXY_TARGET_ENV, resolveEventHubProxyTarget } from './vite.proxy';

// Dev-server-only proxy for the Studio dead-letter view (design D4). The
// non-`VITE_` target comes from `GALAXY_EVENT_HUB_PROXY_TARGET`, so it never
// reaches `import.meta.env` or the bundle: unset means no proxy, an invalid
// target stops the dev server at config load.
const eventHubProxyTarget = resolveEventHubProxyTarget(process.env[EVENT_HUB_PROXY_TARGET_ENV]);

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: { '@': path.resolve(import.meta.dirname, 'src') },
  },
  // Port 5174 keeps Studio side by side with the Project Portal (5173); the
  // dev server listens on loopback only. The proxy forwards `/tmf-api/event`
  // to the guarded event-hub origin with request headers unchanged, and `build`
  // carries no proxy.
  server: {
    port: 5174,
    host: '127.0.0.1',
    strictPort: true,
    proxy: eventHubProxyTarget
      ? {
          '/tmf-api/event': {
            target: eventHubProxyTarget.origin,
            changeOrigin: true,
            secure: true,
          },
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
