import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it, vi } from 'vitest';

const SW_PATH = resolve(process.cwd(), 'public', 'sw.js');

function loadServiceWorkerHarness() {
  const source = readFileSync(SW_PATH, 'utf-8');
  const listeners = new Map();
  const cacheStores = new Map();

  const getStore = (name) => {
    if (!cacheStores.has(name)) cacheStores.set(name, new Map());
    const map = cacheStores.get(name);
    return {
      addAll: vi.fn(async (urls) => {
        for (const u of urls) map.set(u, { url: u, ok: true });
      }),
      put: vi.fn(async (req, res) => {
        const key = typeof req === 'string' ? req : req.url;
        map.set(key, res);
      }),
      match: vi.fn(async (req) => {
        const key = typeof req === 'string' ? req : req.url;
        return map.get(key) || undefined;
      }),
    };
  };

  const cacheObjects = new Map();
  const caches = {
    open: vi.fn(async (name) => {
      if (!cacheObjects.has(name)) cacheObjects.set(name, getStore(name));
      return cacheObjects.get(name);
    }),
    match: vi.fn(async (req) => {
      const key = typeof req === 'string' ? req : req.url;
      for (const store of cacheStores.values()) {
        if (store.has(key)) return store.get(key);
      }
      return undefined;
    }),
    keys: vi.fn(async () => Array.from(cacheStores.keys())),
    delete: vi.fn(async (name) => cacheStores.delete(name)),
  };

  const fetchMock = vi.fn(async (req) => {
    const url = typeof req === 'string' ? req : req.url;
    return {
      ok: true,
      status: 200,
      type: 'basic',
      url,
      clone() {
        return { ...this };
      },
    };
  });

  const selfMock = {
    location: { origin: 'https://pc.tail.ts.net' },
    skipWaiting: vi.fn(async () => {}),
    clients: { claim: vi.fn(async () => {}) },
    addEventListener: (type, fn) => listeners.set(type, fn),
  };

  const factory = new Function('self', 'caches', 'fetch', 'URL', source);
  factory(selfMock, caches, fetchMock, URL);

  return { listeners, caches, cacheStores, cacheObjects, fetchMock, selfMock };
}

describe('public/sw.js — invariante de no caché de API (RM-006)', () => {
  it('JAMÁS intercepta ni cachea rutas /v1/*, /ws/*, /metrics, /health, mutaciones ni orígenes externos', async () => {
    const { listeners, caches, fetchMock } = loadServiceWorkerHarness();
    const onFetch = listeners.get('fetch');
    expect(typeof onFetch).toBe('function');

    const forbidden = [
      { url: 'https://pc.tail.ts.net/v1/sessions', method: 'GET' },
      { url: 'https://pc.tail.ts.net/v1/auth/me', method: 'GET' },
      { url: 'https://pc.tail.ts.net/v1/workspace/known', method: 'GET' },
      { url: 'https://pc.tail.ts.net/v1/remote/devices', method: 'GET' },
      { url: 'https://pc.tail.ts.net/v1/decisions/d_99', method: 'GET' },
      { url: 'https://pc.tail.ts.net/ws/live', method: 'GET' },
      { url: 'https://pc.tail.ts.net/metrics', method: 'GET' },
      { url: 'https://pc.tail.ts.net/health', method: 'GET' },
      { url: 'https://pc.tail.ts.net/v1/sessions/run', method: 'POST' },
      { url: 'https://otro-origen.example/assets/app.js', method: 'GET' },
    ];

    for (const req of forbidden) {
      const respondWith = vi.fn();
      onFetch({ request: req, respondWith });
      expect(respondWith).not.toHaveBeenCalled();
    }
    expect(caches.open).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('cachea assets estáticos con hash bajo /assets/ y sirve de caché en la segunda petición', async () => {
    const { listeners, cacheObjects, fetchMock } = loadServiceWorkerHarness();
    const onFetch = listeners.get('fetch');

    let p1;
    onFetch({
      request: { url: 'https://pc.tail.ts.net/assets/index-abc123.js', method: 'GET', mode: 'cors' },
      respondWith: (p) => { p1 = p; },
    });
    const res1 = await p1;
    expect(res1.ok).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Esperar al microtask de cache.put
    await new Promise((r) => setTimeout(r, 10));
    const store = cacheObjects.get('praxeon-shell-v1');
    expect(store.put).toHaveBeenCalledTimes(1);

    let p2;
    onFetch({
      request: { url: 'https://pc.tail.ts.net/assets/index-abc123.js', method: 'GET', mode: 'cors' },
      respondWith: (p) => { p2 = p; },
    });
    await p2;
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('purga cachés de versiones anteriores al activarse', async () => {
    const { listeners, cacheStores, caches } = loadServiceWorkerHarness();
    cacheStores.set('praxeon-shell-v0', new Map([['/old', {}]]));
    cacheStores.set('praxeon-shell-v1', new Map([['/current', {}]]));

    let waitPromise;
    listeners.get('activate')({ waitUntil: (p) => { waitPromise = p; } });
    await waitPromise;

    expect(caches.delete).toHaveBeenCalledWith('praxeon-shell-v0');
    expect(cacheStores.has('praxeon-shell-v0')).toBe(false);
    expect(cacheStores.has('praxeon-shell-v1')).toBe(true);
  });
});
