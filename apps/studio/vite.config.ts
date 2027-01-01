import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';
import path from 'node:path';

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: { '@': path.resolve(import.meta.dirname, 'src') },
  },
  // Port 5174 keeps Studio side by side with the Project Portal (5173).
  server: { port: 5174 },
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
