import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { resolve } from 'path'

export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: { '@': resolve(__dirname, 'src') },
  },
  server: {
    port: 5175,
    host: '127.0.0.1',   // 只供本機開發；對外用 server.mjs 提供 dist/
    proxy: {
      '/liff': 'http://localhost:5000',
    },
  },
})