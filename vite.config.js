import { defineConfig, loadEnv } from 'vite'

export default defineConfig(({ command, mode }) => {
  if (command === 'build' && process.env.VERCEL === '1') {
    const value = loadEnv(mode, process.cwd()).VITE_API_BASE_URL || ''
    const url = URL.canParse(value) ? new URL(value) : null
    if (!url || url.protocol !== 'https:' || url.username || url.password || url.pathname !== '/' || url.search || url.hash) {
      throw new Error('Set VITE_API_BASE_URL in Vercel to the HTTPS origin of the Render backend.')
    }
  }
  return {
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
  }
})
