// KronVenue scanner service worker: caches the app shell and jsQR so scanning works offline.
// API calls (/api/...) are never intercepted or cached.
const VERSION = 'kv-scan-v2';   // v2: ticket categories and the "Check ID" banner (index.html, scan.js, scan.css)
const JSQR_URL = 'https://cdnjs.cloudflare.com/ajax/libs/jsQR/1.4.0/jsQR.min.js';
const SHELL = [
  './',
  './index.html',
  './scan.js',
  './token.js',
  './scan.css',
  './manifest.webmanifest',
  './icon.svg',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    (async () => {
      const cache = await caches.open(VERSION);
      await cache.addAll(SHELL);
      try {
        // CORS request so it matches the <script crossorigin="anonymous"> request later.
        const res = await fetch(JSQR_URL, { mode: 'cors', credentials: 'omit' });
        if (res.ok) await cache.put(JSQR_URL, res);
      } catch (e) {
        /* offline at install: jsQR is cached on first successful load instead */
      }
      await self.skipWaiting();
    })()
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    (async () => {
      const keys = await caches.keys();
      await Promise.all(keys.filter((k) => k.startsWith('kv-scan-') && k !== VERSION).map((k) => caches.delete(k)));
      await self.clients.claim();
    })()
  );
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  const isJsqr = req.url === JSQR_URL;
  const isShell = url.origin === self.location.origin && !url.pathname.startsWith('/api/') &&
    url.pathname.startsWith(new URL('./', self.location.href).pathname);
  if (!isJsqr && !isShell) return;
  event.respondWith(
    (async () => {
      const cache = await caches.open(VERSION);
      const hit = await cache.match(req, { ignoreSearch: true });
      if (hit) {
        // refresh in the background when online (stale-while-revalidate)
        if (!isJsqr) event.waitUntil(fetch(req).then((r) => r.ok && cache.put(req, r)).catch(() => {}));
        return hit;
      }
      try {
        const res = await fetch(req);
        if (res.ok && (isJsqr || res.type === 'basic')) cache.put(req, res.clone());
        return res;
      } catch (e) {
        if (req.mode === 'navigate') {
          const fallback = await cache.match('./index.html');
          if (fallback) return fallback;
        }
        return new Response('offline', { status: 503, headers: { 'Content-Type': 'text/plain' } });
      }
    })()
  );
});
