import { afterEach, describe, expect, it, vi } from 'vitest';
import { _resetRemoteAuthStateForTests, setRemoteAuthActive } from './api.js';
import {
  INPUT_CHUNK_BYTES,
  MAX_INPUT_FRAME,
  TerminalApiError,
  WS_CLOSE_NORMAL,
  WS_CLOSE_POLICY,
  WS_CLOSE_TERMINAL_GONE,
  WS_CLOSE_TOO_BIG,
  closeTerminal,
  connectTerminalStream,
  createTerminal,
  encodeInputChunks,
  fetchTerminalCapabilities,
  fetchTerminalTicket,
  latin1ToBytes,
  listTerminals,
  nextBackoffMs,
} from './terminal.js';

const jsonResponse = (body, status = 200) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
});

const flush = () => new Promise((r) => setTimeout(r, 0));

class FakeWebSocket {
  static OPEN = 1;
  static CLOSED = 3;
  static instances = [];

  constructor(url) {
    this.url = url;
    this.binaryType = 'blob';
    this.readyState = FakeWebSocket.OPEN;
    this.sent = [];
    this.closed = null;
    FakeWebSocket.instances.push(this);
  }

  send(data) {
    this.sent.push(data);
  }

  close(code = 1000, reason = '') {
    this.readyState = FakeWebSocket.CLOSED;
    this.closed = { code, reason };
  }

  emitOpen() {
    this.onopen?.({});
  }

  emitMessage(data) {
    this.onmessage?.({ data });
  }

  emitClose(code = 1006, reason = '') {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.({ code, reason });
  }
}

afterEach(() => {
  _resetRemoteAuthStateForTests();
  FakeWebSocket.instances = [];
});

describe('terminal.js: REST y bloqueo remoto fail-closed', () => {
  it('envía solo campos permitidos en createTerminal y desempaqueta APIResponse', async () => {
    const calls = [];
    const fakeFetch = async (url, opts) => {
      calls.push({ url, opts });
      if (url.endsWith('/shells')) return jsonResponse({ data: { enabled: true, pty_available: true, shells: [{ id: 'pwsh', label: 'PowerShell 7' }] } });
      if (url.endsWith('/ticket')) return jsonResponse({ data: { ticket: 'tk_123', terminal_id: 'term_1', expires_in: 30 } });
      if (opts?.method === 'POST') return jsonResponse({ data: { id: 'term_1', shell: 'pwsh', status: 'running' } }, 201);
      if (opts?.method === 'DELETE') return jsonResponse({ data: { id: 'term_1', status: 'exited' } });
      return jsonResponse({ data: [{ id: 'term_1' }] });
    };

    const caps = await fetchTerminalCapabilities({ fetchImpl: fakeFetch });
    expect(caps.enabled).toBe(true);

    const created = await createTerminal({ workspace: '/ws/p', cwd: 'web', shellId: 'pwsh', cols: 100, rows: 30 }, { fetchImpl: fakeFetch });
    expect(created.id).toBe('term_1');
    expect(JSON.parse(calls[1].opts.body)).toEqual({ workspace: '/ws/p', cwd: 'web', shell_id: 'pwsh', cols: 100, rows: 30 });

    const listed = await listTerminals('/ws/p', { fetchImpl: fakeFetch });
    expect(listed).toHaveLength(1);
    expect(calls[2].url).toBe('/v1/terminal?workspace=%2Fws%2Fp');

    const ticket = await fetchTerminalTicket('term_1', { fetchImpl: fakeFetch });
    expect(ticket.ticket).toBe('tk_123');

    const closed = await closeTerminal('term_1', { fetchImpl: fakeFetch });
    expect(closed.status).toBe('exited');
  });

  it('conserva status y code del servidor en TerminalApiError', async () => {
    const fakeFetch = async () => jsonResponse({ detail: 'Límite alcanzado', code: 'terminal_limit' }, 429);
    await expect(createTerminal({ workspace: '/ws/p' }, { fetchImpl: fakeFetch })).rejects.toMatchObject({
      name: 'TerminalApiError',
      message: 'Límite alcanzado',
      status: 429,
      code: 'terminal_limit',
    });
  });

  it('falla en cerrado cuando hay sesión remota activa sin tocar la red', async () => {
    setRemoteAuthActive(true);
    const spy = vi.fn();
    const caps = await fetchTerminalCapabilities({ fetchImpl: spy });
    expect(caps.enabled).toBe(false);
    expect(caps.remote_blocked).toBe(true);
    expect(spy).not.toHaveBeenCalled();

    await expect(createTerminal({ workspace: '/ws/p' }, { fetchImpl: spy })).rejects.toBeInstanceOf(TerminalApiError);
    expect(spy).not.toHaveBeenCalled();
  });
});

describe('terminal.js: troceado binario y espera exponencial', () => {
  it('trocea entradas mayores que el límite sin partir caracteres UTF-8 multibyte', () => {
    const big = 'ñ🚀'.repeat(12000); // ~72 KB > MAX_INPUT_FRAME
    const chunks = encodeInputChunks(big, INPUT_CHUNK_BYTES);
    expect(chunks.length).toBeGreaterThan(1);
    for (const c of chunks) {
      expect(c.byteLength).toBeLessThanOrEqual(INPUT_CHUNK_BYTES);
      expect(c.byteLength).toBeLessThanOrEqual(MAX_INPUT_FRAME);
    }
    const decoder = new TextDecoder('utf-8', { fatal: true });
    const rejoined = chunks.map((c) => decoder.decode(c)).join('');
    expect(rejoined).toBe(big);
  });

  it('latin1ToBytes conserva cada octeto', () => {
    expect(Array.from(latin1ToBytes('\x03\x1b[A'))).toEqual([3, 27, 91, 65]);
  });

  it('nextBackoffMs crece exponencialmente hasta maxMs', () => {
    expect([0, 1, 2, 3, 4, 5, 6].map((n) => nextBackoffMs(n))).toEqual([500, 1000, 2000, 4000, 8000, 15000, 15000]);
  });
});

describe('terminal.js: connectTerminalStream', () => {
  const loc = { protocol: 'http:', host: '127.0.0.1:8000' };

  it('conecta solo con ticket en la URL, gestiona binario/control y no reconecta tras exit', async () => {
    let ticketSeq = 0;
    const events = { statuses: [], ready: [], outputs: [], skipped: [], writers: [], exits: [] };

    const handle = connectTerminalStream(
      'term_42',
      {
        onStatus: (s, d) => events.statuses.push([s, d]),
        onReady: (m) => events.ready.push(m),
        onOutput: (b) => events.outputs.push(new TextDecoder().decode(b)),
        onSkipped: (n) => events.skipped.push(n),
        onWriterChange: (a) => events.writers.push(a),
        onExit: (c) => events.exits.push(c),
      },
      {
        fetchTicket: async () => ({ ticket: `tk_${++ticketSeq}` }),
        WebSocketImpl: FakeWebSocket,
        location: loc,
        isRemote: () => false,
        initialSize: { cols: 110, rows: 32 },
      },
    );

    await flush();
    expect(FakeWebSocket.instances).toHaveLength(1);
    const ws = FakeWebSocket.instances[0];
    expect(ws.url).toBe('ws://127.0.0.1:8000/v1/terminal/term_42/stream?ticket=tk_1');
    expect(ws.url).not.toContain('api_key');
    expect(ws.binaryType).toBe('arraybuffer');

    ws.emitOpen();
    ws.emitMessage(JSON.stringify({ type: 'ready', terminal: { id: 'term_42' }, writer: true, truncated: false }));
    ws.emitMessage(new TextEncoder().encode('hola mundo').buffer);
    ws.emitMessage(JSON.stringify({ type: 'skipped', bytes: 2048 }));
    ws.emitMessage(JSON.stringify({ type: 'writer', active: false }));
    await flush();

    expect(events.ready).toEqual([{ type: 'ready', terminal: { id: 'term_42' }, writer: true, truncated: false, reconnected: false }]);
    expect(events.outputs).toEqual(['hola mundo']);
    expect(events.skipped).toEqual([2048]);
    expect(events.writers).toEqual([false]);
    // Tras ready se envía el tamaño inicial
    expect(ws.sent[0]).toBe(JSON.stringify({ type: 'resize', cols: 110, rows: 32 }));

    handle.sendInput('ls\r');
    handle.claim();
    handle.resize(120, 40);
    handle.ping();
    expect(ws.sent[1]).toBeInstanceOf(Uint8Array);
    expect(new TextDecoder().decode(ws.sent[1])).toBe('ls\r');
    expect(ws.sent[2]).toBe(JSON.stringify({ type: 'claim' }));
    expect(ws.sent[3]).toBe(JSON.stringify({ type: 'resize', cols: 120, rows: 40 }));
    expect(ws.sent[4]).toBe(JSON.stringify({ type: 'ping' }));

    // Al salir el proceso, el cierre 1000 NO dispara reconexión
    ws.emitMessage(JSON.stringify({ type: 'exit', code: 7 }));
    await flush();
    ws.emitClose(WS_CLOSE_NORMAL, '');
    expect(events.exits).toEqual([7]);
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it('reconecta con espera creciente y ticket nuevo tras caída transitoria y marca reconnected', async () => {
    let ticketSeq = 0;
    const timers = [];
    const readyEvents = [];
    const statuses = [];

    const handle = connectTerminalStream(
      'term_9',
      {
        onStatus: (s, d) => statuses.push([s, d]),
        onReady: (m) => readyEvents.push(m),
      },
      {
        fetchTicket: async () => ({ ticket: `fresh_${++ticketSeq}` }),
        WebSocketImpl: FakeWebSocket,
        location: loc,
        isRemote: () => false,
        setTimeoutImpl: (fn, delay) => {
          timers.push({ fn, delay });
          return timers.length;
        },
        clearTimeoutImpl: () => {},
        baseBackoffMs: 500,
        maxBackoffMs: 2000,
      },
    );

    await flush();
    const ws1 = FakeWebSocket.instances[0];
    ws1.emitOpen();
    ws1.emitMessage(JSON.stringify({ type: 'ready', writer: true }));
    await flush();
    expect(readyEvents[0].reconnected).toBe(false);

    // Caída de red (1006) → espera 500 ms
    ws1.emitClose(1006, '');
    expect(timers).toHaveLength(1);
    expect(timers[0].delay).toBe(500);

    // Dispara reconexión con ticket nuevo y vuelve a caer antes de abrir → espera 1000 ms
    timers[0].fn();
    await flush();
    const ws2 = FakeWebSocket.instances[1];
    expect(ws2.url).toContain('ticket=fresh_2');
    ws2.emitClose(1006, '');
    expect(timers).toHaveLength(2);
    expect(timers[1].delay).toBe(1000);

    // Segunda reconexión abre bien → ready indica reconnected: true
    timers[1].fn();
    await flush();
    const ws3 = FakeWebSocket.instances[2];
    expect(ws3.url).toContain('ticket=fresh_3');
    ws3.emitOpen();
    ws3.emitMessage(JSON.stringify({ type: 'ready', writer: true }));
    await flush();
    expect(readyEvents[1].reconnected).toBe(true);
    expect(statuses.some(([s]) => s === 'reconnecting')).toBe(true);

    handle.close();
  });

  it('detiene la reconexión ante 4404, 1008, 1009 o ticket 404/403', async () => {
    for (const [closeCode, expectedStatus] of [
      [WS_CLOSE_TERMINAL_GONE, 'gone'],
      [WS_CLOSE_POLICY, 'rejected'],
      [WS_CLOSE_TOO_BIG, 'rejected'],
    ]) {
      FakeWebSocket.instances = [];
      const statuses = [];
      const timerSpy = vi.fn();
      connectTerminalStream(
        'term_x',
        { onStatus: (s) => statuses.push(s) },
        {
          fetchTicket: async () => ({ ticket: 'tk' }),
          WebSocketImpl: FakeWebSocket,
          location: loc,
          isRemote: () => false,
          setTimeoutImpl: timerSpy,
        },
      );
      await flush();
      FakeWebSocket.instances[0].emitClose(closeCode, 'motivo');
      expect(statuses.at(-1)).toBe(expectedStatus);
      expect(timerSpy).not.toHaveBeenCalled();
    }

    // Ticket 404 → gone sin reconectar
    const statuses404 = [];
    const timer404 = vi.fn();
    connectTerminalStream(
      'term_gone',
      { onStatus: (s) => statuses404.push(s) },
      {
        fetchTicket: async () => { throw new TerminalApiError('No existe', 404, 'terminal_not_found'); },
        WebSocketImpl: FakeWebSocket,
        location: loc,
        isRemote: () => false,
        setTimeoutImpl: timer404,
      },
    );
    await flush();
    expect(statuses404.at(-1)).toBe('gone');
    expect(timer404).not.toHaveBeenCalled();

    // Ticket 403 → rejected sin reconectar
    const statuses403 = [];
    connectTerminalStream(
      'term_off',
      { onStatus: (s) => statuses403.push(s) },
      {
        fetchTicket: async () => { throw new TerminalApiError('Desactivada', 403, 'terminal_disabled'); },
        WebSocketImpl: FakeWebSocket,
        location: loc,
        isRemote: () => false,
        setTimeoutImpl: timer404,
      },
    );
    await flush();
    expect(statuses403.at(-1)).toBe('rejected');
    expect(timer404).not.toHaveBeenCalled();
  });
});
