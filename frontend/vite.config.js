import { defineConfig } from 'vite';

const httpPort = process.env.TROLVYN_HTTP_PORT ?? '8000';
const wsPort = process.env.TROLVYN_WS_PORT ?? '8001';

export default defineConfig({
  server: {
    strictPort: true,
    proxy: {
      '/api': `http://127.0.0.1:${httpPort}`,
      '/live': { target: `ws://127.0.0.1:${wsPort}`, ws: true },
    },
  },
});
