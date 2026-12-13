import { defineConfig } from 'vite'

export default defineConfig({
  server: {
    host: '127.0.0.1',
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
        configure: (proxy) => proxy.on('proxyReq', (proxied, req) => {
          if (req.headers.origin === 'http://' + req.headers.host) {
            proxied.setHeader('origin', 'http://127.0.0.1:8000')
          }
        }),
      },
    },
  },
})
