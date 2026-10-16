import { defineConfig, loadEnv } from 'vite';

// Proxy /api without rewriting Host: uenv-web compares it with Origin.
// The target is operator-side configuration, never a browser-selected URL.
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', 'UENV_');
  const proxy = {
    '/api': {
      target: env.UENV_WEB_TARGET || 'http://127.0.0.1:8090',
      changeOrigin: false,
    },
  };
  return {
    // The console has one entry bundle and no modulepreload links to polyfill.
    build: { modulePreload: { polyfill: false } },
    server: { proxy },
    preview: { proxy },
  };
});
