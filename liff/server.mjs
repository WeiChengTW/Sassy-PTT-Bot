// LIFF 正式版伺服器：提供 dist/ 靜態檔，並把 /liff/* 轉發到 bot 的 Flask（:5000）。
// 只綁 127.0.0.1，對外一律經 ngrok。不要改用 Vite dev server 對外（有遠端執行程式風險）。
import http from 'node:http'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const DIST = path.join(path.dirname(fileURLToPath(import.meta.url)), 'dist')
const PORT = Number(process.env.PORT || 5174)
const API_PORT = Number(process.env.API_PORT || 5000)

const TYPES = {
  '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8', '.json': 'application/json', '.svg': 'image/svg+xml',
  '.png': 'image/png', '.jpg': 'image/jpeg', '.webp': 'image/webp', '.ico': 'image/x-icon',
  '.woff2': 'font/woff2', '.woff': 'font/woff',
}

function proxy(req, res) {
  const upstream = http.request(
    { host: '127.0.0.1', port: API_PORT, method: req.method, path: req.url, headers: req.headers },
    (up) => {
      res.writeHead(up.statusCode, up.headers)
      up.on('error', () => res.destroy())
      up.pipe(res)
    },
  )
  upstream.on('error', () => {
    if (res.headersSent) return res.destroy()
    res.writeHead(502, { 'Content-Type': 'application/json' })
    res.end('{"error":"bot_unavailable"}')
  })
  res.on('close', () => upstream.destroy())
  req.pipe(upstream)
}

function notFound(res) {
  res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' })
  res.end('Not found')
}

function serveStatic(req, res, pathname) {
  let file
  try {
    file = path.join(DIST, decodeURIComponent(pathname))
  } catch {
    return notFound(res)
  }
  if (file.includes('\0') || (file !== DIST && !file.startsWith(DIST + path.sep))) return notFound(res)

  fs.stat(file, (err, st) => {
    const isFile = !err && st.isFile()
    // 有副檔名卻不存在 → 404；其餘是前端路由（/trips/:id、/profile/:userId），交給 index.html
    if (!isFile && (pathname.startsWith('/assets/') || TYPES[path.extname(file)])) return notFound(res)
    const target = isFile ? file : path.join(DIST, 'index.html')
    const stream = fs.createReadStream(target)
    stream.on('error', () => (res.headersSent ? res.destroy() : notFound(res)))
    stream.on('open', () => {
      res.writeHead(200, {
        'Content-Type': TYPES[path.extname(target)] || 'application/octet-stream',
        // assets 檔名含雜湊可長期快取；index.html 每次都要重新確認，改版才會立刻生效
        'Cache-Control': pathname.startsWith('/assets/') ? 'public, max-age=31536000, immutable' : 'no-cache',
        'X-Content-Type-Options': 'nosniff',
      })
      if (req.method === 'HEAD') { stream.destroy(); return res.end() }
      stream.pipe(res)
    })
  })
}

http.createServer((req, res) => {
  const pathname = req.url.split('?')[0]
  if (pathname.startsWith('/liff/')) return proxy(req, res)
  if (req.method !== 'GET' && req.method !== 'HEAD') {
    res.writeHead(405, { Allow: 'GET, HEAD' })
    return res.end()
  }
  serveStatic(req, res, pathname)
}).listen(PORT, '127.0.0.1', () => console.log(`LIFF on http://127.0.0.1:${PORT}`))
