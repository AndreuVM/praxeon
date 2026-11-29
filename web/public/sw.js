/**
 * Service Worker de PRAXEON PWA (AR-05 · RM-006).
 *
 * Invariante estricto de seguridad:
 * - JAMÁS cachea respuestas de la API (`/v1/*`), WebSockets (`/ws/*`), métricas (`/metrics`),
 *   salud (`/health`), documentación (`/docs`, `/openapi.json`) ni peticiones que no sean `GET`.
 * - Solo cachea assets estáticos del shell (el bundle bajo `/assets/*`, iconos y manifest).
 */

const SHELL_CACHE = 'praxeon-shell-v1';
const SHELL_ASSETS = ['/', '/manifest.webmanifest', '/favicon.svg', '/icon-192.png', '/icon-512.png'];

const FORBIDDEN_PREFIXES = ['/v1/', '/ws/', '/metrics', '/health', '/docs', '/openapi.json', '/redoc'];

function isForbiddenPath(pathname) {
  if (!pathname) return true;
  if (pathname === '/v1' || pathname === '/ws') return true;
  return FORBIDDEN_PREFIXES.some((prefix) => pathname.startsWith(prefix));
}

function isCacheableStaticRequest(request, origin) {
  if (!request || request.method !== 'GET') return false;
  let url;
  try {
    url = new URL(request.url);
  } catch {
    return false;
  }
  if (url.origin !== origin) return false;
  if (isForbiddenPath(url.pathname)) return false;
  if (url.search && !url.pathname.startsWith('/assets/')) return false;
  return (
    url.pathname.startsWith('/assets/') ||
    url.pathname === '/manifest.webmanifest' ||
    url.pathname === '/favicon.svg' ||
    url.pathname === '/icon-192.png' ||
    url.pathname === '/icon-512.png' ||
    url.pathname === '/praxeon-isotipo.svg' ||
    url.pathname === '/praxeon-logo.svg'
  );
}

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches
      .open(SHELL_CACHE)
      .then((cache) => cache.addAll(SHELL_ASSETS))
      .catch(() => {})
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((k) => k.startsWith('praxeon-') && k !== SHELL_CACHE)
            .map((k) => caches.delete(k)),
        ),
      )
      .then(() => self.clients.claim()),
  );
});

self.addEventListener('fetch', (event) => {
  const { request } = event;
  if (!request || request.method !== 'GET') return;

  let url;
  try {
    url = new URL(request.url);
  } catch {
    return;
  }

  // Regla absoluta: nunca interceptar ni cachear rutas de API, WS, métricas, salud ni orígenes externos
  if (url.origin !== self.location.origin || isForbiddenPath(url.pathname)) {
    return;
  }

  // Navegación HTML: siempre red primero; solo usa el shell '/' si no hay red
  if (request.mode === 'navigate') {
    event.respondWith(
      fetch(request).catch(() => caches.match('/')),
    );
    return;
  }

  if (!isCacheableStaticRequest(request, self.location.origin)) {
    return;
  }

  // Assets estáticos con hash: caché primero, si falta se obtiene de red y se guarda
  if (url.pathname.startsWith('/assets/')) {
    event.respondWith(
      caches.match(request).then((cached) => {
        if (cached) return cached;
        return fetch(request).then((response) => {
          if (response && response.ok && response.type === 'basic') {
            const copy = response.clone();
            caches.open(SHELL_CACHE).then((cache) => cache.put(request, copy)).catch(() => {});
          }
          return response;
        });
      }),
    );
    return;
  }

  // Manifest e iconos: red primero con respaldo en caché
  event.respondWith(
    fetch(request)
      .then((response) => {
        if (response && response.ok && response.type === 'basic') {
          const copy = response.clone();
          caches.open(SHELL_CACHE).then((cache) => cache.put(request, copy)).catch(() => {});
        }
        return response;
      })
      .catch(() => caches.match(request)),
  );
});
