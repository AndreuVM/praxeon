/**
 * Cliente REST y WebSocket de la terminal integrada (RQ-013, plan §3 y §6.2).
 *
 * - Solo funciona en el escritorio local (fail-closed si hay sesión remota o túnel relay activo).
 * - El WebSocket se autentica EXCLUSIVAMENTE con un ticket de un solo uso ligado a la terminal
 *   (`POST /v1/terminal/{id}/ticket`); la clave de la API nunca viaja en la URL.
 * - La entrada/salida va en marcos binarios; los mensajes grandes se trocean por debajo de 64 KB
 *   para respetar el tope del servidor (`1009`).
 * - Si la conexión cae de forma transitoria, reconecta con espera creciente pidiendo un ticket nuevo.
 */
import { authFetch, getRelayTunnelClient, isRemoteAuthActive } from './api.js';

const BASE = '/v1/terminal';

export const MAX_INPUT_FRAME = 64 * 1024;
export const INPUT_CHUNK_BYTES = 32 * 1024;

export const WS_CLOSE_NORMAL = 1000;
export const WS_CLOSE_POLICY = 1008;
export const WS_CLOSE_TOO_BIG = 1009;
export const WS_CLOSE_TERMINAL_GONE = 4404;

export const DEFAULT_BASE_BACKOFF_MS = 500;
export const DEFAULT_MAX_BACKOFF_MS = 15000;

const textEncoder = new TextEncoder();

export class TerminalApiError extends Error {
  constructor(message, status = 0, code = 'terminal_error') {
    super(message);
    this.name = 'TerminalApiError';
    this.status = status;
    this.code = code;
  }
}

function isRemoteClient() {
  return Boolean(isRemoteAuthActive() || getRelayTunnelClient());
}

function assertLocalClient() {
  if (isRemoteClient()) {
    throw new TerminalApiError(
      'La terminal integrada solo está disponible en el escritorio local.',
      403,
      'terminal_local_only',
    );
  }
}

async function call(path, options, fetchImpl = authFetch) {
  assertLocalClient();
  const res = await fetchImpl(`${BASE}${path}`, options);
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    let code = 'terminal_error';
    try {
      const body = await res.json();
      if (typeof body?.detail === 'string' && body.detail) detail = body.detail;
      else if (body?.detail != null) detail = JSON.stringify(body.detail);
      if (typeof body?.code === 'string' && body.code) code = body.code;
    } catch {
      /* cuerpo no JSON */
    }
    throw new TerminalApiError(detail, res.status, code);
  }
  const json = await res.json();
  return json?.data;
}

/** Capacidades del equipo: `enabled`, `pty_available`, `shells`, `default_shell`, `max_terminals`, `install_hint`. */
export async function fetchTerminalCapabilities({ fetchImpl = authFetch } = {}) {
  if (isRemoteClient()) {
    return {
      enabled: false,
      pty_available: false,
      backend: null,
      install_hint: null,
      max_terminals: 0,
      shells: [],
      default_shell: null,
      buffer_bytes: 0,
      remote_blocked: true,
    };
  }
  return call('/shells', undefined, fetchImpl);
}

/** Lista las terminales del servidor (filtradas por workspace si se indica). Nunca incluye salida. */
export async function listTerminals(workspace = null, { fetchImpl = authFetch } = {}) {
  const qs = workspace ? `?workspace=${encodeURIComponent(workspace)}` : '';
  const data = await call(qs, undefined, fetchImpl);
  return Array.isArray(data) ? data : [];
}

/** Crea una terminal nueva en el servidor. Solo envía los campos admitidos por la API (`extra="forbid"`). */
export async function createTerminal({ workspace, cwd, shellId, cols, rows } = {}, { fetchImpl = authFetch } = {}) {
  const body = {};
  if (workspace) body.workspace = workspace;
  if (cwd) body.cwd = cwd;
  if (shellId) body.shell_id = shellId;
  if (Number.isInteger(cols) && cols > 0) body.cols = cols;
  if (Number.isInteger(rows) && rows > 0) body.rows = rows;
  return call('', { method: 'POST', body: JSON.stringify(body) }, fetchImpl);
}

/** Cierra una terminal y termina su árbol de procesos en el servidor. */
export async function closeTerminal(terminalId, { fetchImpl = authFetch } = {}) {
  return call(`/${encodeURIComponent(terminalId)}`, { method: 'DELETE' }, fetchImpl);
}

/** Solicita un ticket de un solo uso (30 s) ligado a `terminalId` para abrir el WebSocket. */
export async function fetchTerminalTicket(terminalId, { fetchImpl = authFetch } = {}) {
  return call(`/${encodeURIComponent(terminalId)}/ticket`, { method: 'POST' }, fetchImpl);
}

/** Espera exponencial acotada para reconexión del WebSocket (500 ms, 1 s, 2 s, 4 s, 8 s, 15 s…). */
export function nextBackoffMs(attempt, { baseMs = DEFAULT_BASE_BACKOFF_MS, maxMs = DEFAULT_MAX_BACKOFF_MS } = {}) {
  const n = Math.max(0, Math.floor(Number(attempt) || 0));
  return Math.min(maxMs, Math.round(baseMs * (2 ** n)));
}

/**
 * Codifica texto o bytes en trozos `Uint8Array` de como máximo `maxBytes` (sin superar `MAX_INPUT_FRAME`).
 * Evita partir secuencias UTF-8 multibyte entre marcos cuando sea posible.
 */
export function encodeInputChunks(input, maxBytes = INPUT_CHUNK_BYTES) {
  const limit = Math.max(4, Math.min(MAX_INPUT_FRAME, Math.floor(maxBytes)));
  const bytes = input instanceof Uint8Array
    ? input
    : typeof input === 'string'
      ? textEncoder.encode(input)
      : new Uint8Array(0);
  if (bytes.byteLength === 0) return [];
  if (bytes.byteLength <= limit) return [bytes];

  const chunks = [];
  let offset = 0;
  while (offset < bytes.byteLength) {
    let end = Math.min(offset + limit, bytes.byteLength);
    if (end < bytes.byteLength) {
      // Retroceder si el corte cae en medio de un carácter UTF-8 multibyte (bytes 10xxxxxx)
      let safeEnd = end;
      while (safeEnd > offset && (bytes[safeEnd] & 0xc0) === 0x80) safeEnd -= 1;
      if (safeEnd > offset) end = safeEnd;
    }
    chunks.push(bytes.subarray(offset, end));
    offset = end;
  }
  return chunks;
}

/** Convierte una cadena binaria Latin-1 (evento `onBinary` de xterm.js) a `Uint8Array`. */
export function latin1ToBytes(str) {
  if (typeof str !== 'string' || !str.length) return new Uint8Array(0);
  const out = new Uint8Array(str.length);
  for (let i = 0; i < str.length; i += 1) out[i] = str.charCodeAt(i) & 0xff;
  return out;
}

/**
 * Abre y mantiene el canal WebSocket `/v1/terminal/{id}/stream` con autenticación por ticket efímero
 * y reconexión con espera creciente. Cerrar el manejador NO mata la shell en el servidor.
 */
export function connectTerminalStream(terminalId, callbacks = {}, options = {}) {
  const {
    onStatus,
    onReady,
    onOutput,
    onSkipped,
    onWriterChange,
    onExit,
    onError,
  } = callbacks;

  const {
    fetchTicket = fetchTerminalTicket,
    WebSocketImpl = typeof WebSocket !== 'undefined' ? WebSocket : null,
    location = typeof window !== 'undefined' ? window.location : null,
    isRemote = isRemoteClient,
    setTimeoutImpl = setTimeout,
    clearTimeoutImpl = clearTimeout,
    baseBackoffMs = DEFAULT_BASE_BACKOFF_MS,
    maxBackoffMs = DEFAULT_MAX_BACKOFF_MS,
    initialSize = null,
  } = options;

  let ws = null;
  let closedManually = false;
  let exited = false;
  let attempt = 0;
  let reconnectTimer = null;
  let connectSeq = 0;
  let receivedReadyOnce = false;
  let lastSize = initialSize && Number.isInteger(initialSize.cols) && Number.isInteger(initialSize.rows)
    ? { cols: initialSize.cols, rows: initialSize.rows }
    : null;
  // Cadena para respetar el orden de llegada si el entorno entrega Blob en vez de ArrayBuffer
  let messageChain = Promise.resolve();

  const clearTimer = () => {
    if (reconnectTimer !== null) {
      clearTimeoutImpl(reconnectTimer);
      reconnectTimer = null;
    }
  };

  const isOpen = () => Boolean(ws && ws.readyState === (WebSocketImpl?.OPEN ?? 1));

  const sendJson = (payload) => {
    if (!isOpen()) return false;
    try {
      ws.send(JSON.stringify(payload));
      return true;
    } catch {
      return false;
    }
  };

  const scheduleReconnect = (detail = {}) => {
    if (closedManually || exited) return;
    clearTimer();
    const delayMs = nextBackoffMs(attempt, { baseMs: baseBackoffMs, maxMs: maxBackoffMs });
    attempt += 1;
    onStatus?.('reconnecting', { ...detail, attempt, delayMs });
    reconnectTimer = setTimeoutImpl(() => {
      reconnectTimer = null;
      connect();
    }, delayMs);
  };

  const handleTextMessage = (rawText) => {
    let msg;
    try {
      msg = JSON.parse(rawText);
    } catch {
      return;
    }
    if (!msg || typeof msg !== 'object') return;
    switch (msg.type) {
      case 'ready': {
        const reconnected = receivedReadyOnce;
        receivedReadyOnce = true;
        attempt = 0;
        onStatus?.('connected', {
          reconnected,
          writer: Boolean(msg.writer),
          truncated: Boolean(msg.truncated),
          terminalStatus: msg.terminal?.status || 'running',
        });
        onReady?.({ ...msg, reconnected });
        if (lastSize && msg.writer !== false && msg.terminal?.status !== 'exited') {
          sendJson({ type: 'resize', cols: lastSize.cols, rows: lastSize.rows });
        }
        break;
      }
      case 'skipped':
        if (typeof msg.bytes === 'number' && msg.bytes > 0) onSkipped?.(msg.bytes);
        break;
      case 'writer':
        onWriterChange?.(Boolean(msg.active));
        break;
      case 'exit':
        exited = true;
        clearTimer();
        onExit?.(msg.code ?? null);
        onStatus?.('exited', { code: msg.code ?? null });
        break;
      case 'pong':
        break;
      default:
        break;
    }
  };

  const handleIncoming = (rawData) => {
    messageChain = messageChain.then(async () => {
      if (closedManually) return;
      if (typeof rawData === 'string') {
        handleTextMessage(rawData);
        return;
      }
      if (rawData instanceof ArrayBuffer) {
        if (rawData.byteLength > 0) onOutput?.(new Uint8Array(rawData));
        return;
      }
      if (ArrayBuffer.isView(rawData)) {
        if (rawData.byteLength > 0) onOutput?.(new Uint8Array(rawData.buffer, rawData.byteOffset, rawData.byteLength));
        return;
      }
      if (typeof Blob !== 'undefined' && rawData instanceof Blob) {
        const buf = await rawData.arrayBuffer();
        if (!closedManually && buf.byteLength > 0) onOutput?.(new Uint8Array(buf));
      }
    });
  };

  async function connect() {
    if (closedManually || exited) return;
    const seq = ++connectSeq;

    if (isRemote()) {
      onStatus?.('rejected', { code: WS_CLOSE_POLICY, reason: 'La terminal solo está disponible en el escritorio local.' });
      return;
    }
    if (!WebSocketImpl || !location?.host) {
      onStatus?.('rejected', { code: WS_CLOSE_POLICY, reason: 'WebSocket no disponible en este entorno.' });
      return;
    }

    onStatus?.(receivedReadyOnce ? 'reconnecting' : 'connecting', { attempt });

    let ticketData;
    try {
      ticketData = await fetchTicket(terminalId);
    } catch (err) {
      if (closedManually || seq !== connectSeq) return;
      const status = err?.status || 0;
      if (status === 404 || err?.code === 'terminal_not_found') {
        onStatus?.('gone', { code: WS_CLOSE_TERMINAL_GONE, reason: err?.message || 'La terminal ya no existe.' });
        return;
      }
      if (status === 401 || status === 403 || err?.code === 'terminal_disabled' || err?.code === 'terminal_local_only') {
        onStatus?.('rejected', { code: WS_CLOSE_POLICY, reason: err?.message || 'Acceso denegado a la terminal.' });
        return;
      }
      onError?.(err);
      scheduleReconnect({ reason: err?.message || 'No se pudo obtener el ticket de la terminal.' });
      return;
    }

    if (closedManually || exited || seq !== connectSeq) return;
    const ticket = ticketData?.ticket;
    if (!ticket || typeof ticket !== 'string') {
      scheduleReconnect({ reason: 'El servidor no devolvió un ticket válido.' });
      return;
    }

    const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const wsUrl = `${protocol}//${location.host}${BASE}/${encodeURIComponent(terminalId)}/stream?ticket=${encodeURIComponent(ticket)}`;

    let socket;
    try {
      socket = new WebSocketImpl(wsUrl);
      socket.binaryType = 'arraybuffer';
    } catch (err) {
      onError?.(err);
      scheduleReconnect({ reason: err?.message || 'No se pudo abrir la conexión WebSocket.' });
      return;
    }

    ws = socket;

    socket.onopen = () => {
      if (closedManually || socket !== ws) return;
      attempt = 0;
    };

    socket.onmessage = (event) => {
      if (closedManually || socket !== ws) return;
      handleIncoming(event?.data);
    };

    socket.onerror = (err) => {
      if (closedManually || socket !== ws) return;
      onError?.(err);
    };

    socket.onclose = (event) => {
      if (socket !== ws) return;
      ws = null;
      if (closedManually || exited) return;

      const code = event?.code ?? 1006;
      const reason = String(event?.reason || '');

      if (code === WS_CLOSE_TERMINAL_GONE) {
        onStatus?.('gone', { code, reason: reason || 'La terminal ya no existe.' });
        return;
      }
      if (code === WS_CLOSE_POLICY || code === WS_CLOSE_TOO_BIG) {
        onStatus?.('rejected', { code, reason: reason || 'Conexión rechazada por el servidor.' });
        return;
      }
      if (code === WS_CLOSE_NORMAL) {
        onStatus?.('disconnected', { code, reason });
        return;
      }
      scheduleReconnect({ code, reason });
    };
  }

  connect();

  return {
    sendInput(data) {
      if (!isOpen()) return false;
      const chunks = encodeInputChunks(data);
      if (!chunks.length) return false;
      try {
        for (const chunk of chunks) ws.send(chunk);
        return true;
      } catch {
        return false;
      }
    },
    resize(cols, rows) {
      if (!Number.isInteger(cols) || !Number.isInteger(rows) || cols <= 0 || rows <= 0) return false;
      lastSize = { cols, rows };
      return sendJson({ type: 'resize', cols, rows });
    },
    claim() {
      return sendJson({ type: 'claim' });
    },
    ping() {
      return sendJson({ type: 'ping' });
    },
    reconnectNow() {
      if (closedManually || exited) return;
      clearTimer();
      attempt = 0;
      const prev = ws;
      ws = null;
      if (prev) {
        prev.onopen = null;
        prev.onmessage = null;
        prev.onerror = null;
        prev.onclose = null;
        try {
          prev.close(WS_CLOSE_NORMAL, 'reconnect');
        } catch {
          /* noop */
        }
      }
      connect();
    },
    close() {
      closedManually = true;
      connectSeq += 1;
      clearTimer();
      const prev = ws;
      ws = null;
      if (prev) {
        prev.onopen = null;
        prev.onmessage = null;
        prev.onerror = null;
        prev.onclose = null;
        try {
          prev.close(WS_CLOSE_NORMAL, 'manual_close');
        } catch {
          /* noop */
        }
      }
    },
  };
}
