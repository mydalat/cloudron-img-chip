import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// Staff open the app on older iPhones too. Vite 8's default target (baseline-widely-available: Safari/iOS 16.4) lets the
// CSS minifier rewrite (max-width: 720px) as the range form (width <= 720px), which Safari before 16.4 ignores, dropping
// every mobile rule. Build JS and CSS for Safari/iOS 15.4 (the oldest iPhone in use runs 15.5; <dialog>, dvh, Web Locks
// arrive in 15.4) and the matching Chrome, Edge and Firefox.
const TARGET = ['es2020', 'safari15.4', 'ios15.4', 'chrome100', 'edge100', 'firefox100']

export default defineConfig({
  plugins: [react()],
  build: {
    target: TARGET,
    cssTarget: TARGET,
  },
  server: {
    proxy: {
      '/api': {
        target: `http://127.0.0.1:${process.env.API_PORT || 8000}`,
        configure(proxy) {
          proxy.on('proxyRes', (upstream, req, res) => {
            if (req.url === '/api/events') {
              res.once('close', () => upstream.destroy())
            }
          })
        },
      },
    },
  },
})
