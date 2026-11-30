import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  _resetRemoteAuthStateForTests,
  approveExecutionNode,
  authFetch,
  clearApiKey,
  clearRemoteOperatorToken,
  confirmDecision,
  createWebSocketStream,
  fetchKnownWorkspaces,
  fetchSessions,
  getRemoteOperatorToken,
  isRemoteAuthActive,
  runMission,
  setRemoteAuthActive,
  setRemoteOperatorToken,
} from './api';
import { uploadAttachment } from './attachments';

function makeResponse(status, body = {}, headers = {}) {
  const text = typeof body === 'string' ? body : JSON.stringify(body);
  const hdrs = new Headers(headers);
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: hdrs,
    json: async () => (typeof body === 'string' ? JSON.parse(body) : body),
    text: async () => text,
  };
}

function makeMemoryStorage() {
  const map = new Map();
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => map.set(k, String(v)),
    removeItem: (k) => map.delete(k),
    clear: () => map.clear(),
  };
}

describe('remote authFetch, operator token y WS', () => {
  let originalFetch;
  let originalWindow;
  let originalWebSocket;
  let events;

  beforeEach(() => {
    originalFetch = globalThis.fetch;
    originalWindow = globalThis.window;
    originalWebSocket = globalThis.WebSocket;
    events = [];
    globalThis.window = {
      location: { protocol: 'https:', host: 'pc.tail.ts.net', pathname: '/', search: '', hash: '' },
      sessionStorage: makeMemoryStorage(),
      localStorage: makeMemoryStorage(),
      dispatchEvent: (ev) => events.push(ev),
    };
    clearApiKey();
    clearRemoteOperatorToken();
    _resetRemoteAuthStateForTests();
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    globalThis.window = originalWindow;
    globalThis.WebSocket = originalWebSocket;
    vi.restoreAllMocks();
  });

  it('refresca una sola vez (single-flight) ante múltiples 401 concurrentes y reintenta todas las peticiones', async () => {
    setRemoteAuthActive(true);
    let refreshed = false;
    let refreshCalls = 0;

    globalThis.fetch = vi.fn(async (url) => {
      if (url === '/v1/remote/token/refresh') {
        refreshCalls += 1;
        await new Promise((r) => setTimeout(r, 15));
        refreshed = true;
        return makeResponse(200, { data: { device: { device_id: 'dev_1' } } });
      }
      if (!refreshed) return makeResponse(401, { detail: 'expired' });
      return makeResponse(200, { data: [{ path: '/ws/a' }] });
    });

    const [r1, r2, r3] = await Promise.all([
      authFetch('/v1/workspace/known'),
      authFetch('/v1/sessions?workspace=%2Fws%2Fa'),
      authFetch('/v1/auth/me'),
    ]);

    expect(refreshCalls).toBe(1);
    expect(r1.status).toBe(200);
    expect(r2.status).toBe(200);
    expect(r3.status).toBe(200);
    expect(events.filter((e) => e.type === 'praxeon:unauthorized')).toHaveLength(0);
  });

  it('emite praxeon:remote-paused en 503 sin borrar el estado de sesión remota ni pedir login', async () => {
    setRemoteAuthActive(true);
    globalThis.fetch = vi.fn(async (url) => {
      if (url === '/v1/remote/token/refresh') {
        return makeResponse(503, { detail: 'Acceso remoto pausado' });
      }
      return makeResponse(401, { detail: 'expired' });
    });

    const res = await authFetch('/v1/workspace/known');
    expect(res.status).toBe(503);
    expect(isRemoteAuthActive()).toBe(true);
    expect(events.some((e) => e.type === 'praxeon:remote-paused')).toBe(true);
    expect(events.some((e) => e.type === 'praxeon:unauthorized')).toBe(false);
  });

  it('jamás persiste X-Remote-Operator-Token en localStorage y solo lo envía en acciones Full Access explícitas', async () => {
    setRemoteAuthActive(true);
    setRemoteOperatorToken('rop_secret_123');
    expect(getRemoteOperatorToken()).toBe('rop_secret_123');
    expect(globalThis.window.localStorage.getItem('praxeon_remote_operator_token')).toBeNull();

    const seenHeaders = [];
    globalThis.fetch = vi.fn(async (url, init) => {
      seenHeaders.push({ url, token: init?.headers?.get?.('X-Remote-Operator-Token') || null });
      return makeResponse(200, { data: [] });
    });

    await fetchKnownWorkspaces();
    await fetchSessions('/ws/uno');
    await runMission({ goal: 'sandbox', execution_mode: 'local_restricted', workspace_root: '/ws/uno' });
    await runMission({ goal: 'host', execution_mode: 'full_access', full_access_confirmed: true, workspace_root: '/ws/uno' });
    await confirmDecision('d_1', true, 'ok', 'op', 'operator', { includeRemoteOperatorToken: true });
    await approveExecutionNode('wfx-1', 'n1', true, '', { includeRemoteOperatorToken: true });

    expect(seenHeaders[0]).toEqual({ url: '/v1/workspace/known', token: null });
    expect(seenHeaders[1]).toEqual({ url: '/v1/sessions?workspace=%2Fws%2Funo', token: null });
    expect(seenHeaders[2]).toEqual({ url: '/v1/sessions/run', token: null });
    expect(seenHeaders[3]).toEqual({ url: '/v1/sessions/run', token: 'rop_secret_123' });
    expect(seenHeaders[4]).toEqual({ url: '/v1/decisions/d_1/confirm', token: 'rop_secret_123' });
    expect(seenHeaders[5]).toEqual({ url: '/v1/workflows/executions/wfx-1/nodes/n1/approve', token: 'rop_secret_123' });
  });

  it('envía remember_scope en confirmDecision solo cuando es chat o workspace', async () => {
    const bodies = [];
    globalThis.fetch = vi.fn(async (_url, init) => {
      bodies.push(JSON.parse(init?.body || '{}'));
      return makeResponse(200, { status: 'ok', data: { decision_id: 'd_1', approved: true } });
    });

    await confirmDecision('d_1', true, 'ok', 'op', 'operator');
    await confirmDecision('d_2', true, 'ok', 'op', 'operator', { rememberScope: 'once' });
    await confirmDecision('d_3', true, 'ok', 'op', 'operator', { rememberScope: 'chat' });
    await confirmDecision('d_4', true, 'ok', 'op', 'operator', { rememberScope: 'workspace' });

    expect(bodies[0].remember_scope).toBeUndefined();
    expect(bodies[1].remember_scope).toBeUndefined();
    expect(bodies[2].remember_scope).toBe('chat');
    expect(bodies[3].remember_scope).toBe('workspace');
  });

  it('pasa workspace explícito al subir adjuntos desde móvil', async () => {
    let calledUrl = '';
    globalThis.fetch = vi.fn(async (url) => {
      calledUrl = url;
      return makeResponse(200, { data: { rel_path: '.praxeon/attachments/s1/a.txt', name: 'a.txt', size: 4, mime: 'text/plain' } });
    });

    await uploadAttachment('s1', { name: 'a.txt', type: 'text/plain' }, '/proyectos/demo');
    expect(calledUrl).toContain('session=s1');
    expect(calledUrl).toContain('name=a.txt');
    expect(calledUrl).toContain('workspace=%2Fproyectos%2Fdemo');
  });

  it('solicita ws-ticket también para sesiones remotas autenticadas por cookie (sin apiKey)', async () => {
    setRemoteAuthActive(true);
    const openedUrls = [];
    globalThis.fetch = vi.fn(async (url) => {
      if (url === '/v1/sessions/s-42/ws-ticket') {
        return makeResponse(200, { ticket: 'wst_remote_999' });
      }
      return makeResponse(200, {});
    });
    globalThis.WebSocket = class FakeWS {
      constructor(url) {
        openedUrls.push(url);
      }
      close() {}
      send() {}
    };

    const handle = createWebSocketStream('s-42', () => {}, () => {}, () => 7);
    await new Promise((r) => setTimeout(r, 15));
    handle.close();

    expect(openedUrls).toHaveLength(1);
    expect(openedUrls[0]).toBe('wss://pc.tail.ts.net/v1/sessions/s-42/stream?after_sequence=7&ticket=wst_remote_999');
  });

  it('usa el after_sequence más reciente en onopen/reconnectNow y detiene reconexión si el dispositivo fue revocado (1008)', async () => {
    setRemoteAuthActive(true);
    let seq = 5;
    const sockets = [];
    const sent = [];
    const statuses = [];

    globalThis.fetch = vi.fn(async (url) => {
      if (url === '/v1/sessions/s-99/ws-ticket') {
        return makeResponse(200, { ticket: `wst_${sockets.length}` });
      }
      return makeResponse(200, {});
    });

    globalThis.WebSocket = class FakeWS {
      constructor(url) {
        this.url = url;
        this.readyState = 1;
        sockets.push(this);
      }
      send(msg) {
        sent.push(JSON.parse(msg));
      }
      close() {
        this.readyState = 3;
      }
    };
    globalThis.WebSocket.OPEN = 1;
    globalThis.WebSocket.CONNECTING = 0;

    const handle = createWebSocketStream('s-99', () => {}, (st) => statuses.push(st), () => seq);
    await new Promise((r) => setTimeout(r, 15));
    expect(sockets).toHaveLength(1);

    // Simular que REST rellenó hasta la secuencia 12 antes de completarse onopen
    seq = 12;
    sockets[0].onopen?.();
    expect(sent[0]).toEqual({ action: 'sync', after_sequence: 12 });

    // Cierre 1008 por pausa -> dispara evento de pausa
    sockets[0].onclose?.({ code: 1008, reason: 'Acceso remoto pausado desde el escritorio.' });
    expect(statuses).toContain('paused');
    expect(events.some((e) => e.type === 'praxeon:remote-paused')).toBe(true);

    // Reconexión inmediata tras reanudar
    seq = 19;
    handle.reconnectNow();
    await new Promise((r) => setTimeout(r, 20));
    expect(sockets.length).toBeGreaterThanOrEqual(2);
    expect(sockets[sockets.length - 1].url).toContain('after_sequence=19');

    // Cierre 1008 por revocación -> dispara evento de revocación y NO reintenta
    const countBeforeRevoke = sockets.length;
    sockets[sockets.length - 1].onclose?.({ code: 1008, reason: 'Dispositivo revocado desde el escritorio.' });
    expect(statuses).toContain('revoked');
    expect(events.some((e) => e.type === 'praxeon:remote-revoked')).toBe(true);
    handle.close();
    expect(sockets.length).toBe(countBeforeRevoke);
  });
});
