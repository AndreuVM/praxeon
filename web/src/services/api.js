/**
 * PRAXEON API & WebSocket Client
 * Conecta la UI React con el backend FastAPI (1.0-B).
 * Incluye gestión de autenticación, inyección de API Keys y handshake seguro para WebSockets.
 */

const API_BASE = '/v1';
const API_KEY_STORAGE_KEY = 'praxeon_api_key';
const REMOTE_OPERATOR_TOKEN_KEY = 'praxeon_remote_operator_token';

/**
 * Consume el token de sesión entregado por la app de escritorio en el fragmento (#token=...).
 * Se guarda en memoria y en `sessionStorage` (nunca en `localStorage`) para que recargar la ventana
 * (F5 / Ctrl+R) mantenga la sesión local sin volver a pedir la clave, y se borra de la URL.
 */
function consumeTokenFromHash() {
  if (typeof window === 'undefined' || !window.location) return null;
  try {
    const match = /[#&]token=([^&]+)/.exec(window.location.hash || '');
    if (!match) return null;
    const token = decodeURIComponent(match[1]);
    window.history.replaceState(null, '', window.location.pathname + window.location.search);
    try {
      window.sessionStorage?.setItem(API_KEY_STORAGE_KEY, token);
    } catch {
      /* almacenamiento restringido: se conserva en memoria */
    }
    return token;
  } catch {
    return null;
  }
}

let inMemoryApiKey = (typeof window !== 'undefined' && window.__PRAXEON_API_KEY__) || consumeTokenFromHash() || null;
let inMemoryRemoteOperatorToken = null;
let remoteSessionActive = false;
let inflightRemoteRefresh = null;
let activeRelayTunnel = null;

/**
 * Almacén de sesión: la clave vive solo mientras la ventana/pestaña esté abierta (nunca en localStorage,
 * que persiste en disco y es legible por cualquier script inyectado).
 */
function sessionStore() {
  try {
    return typeof window !== 'undefined' ? window.sessionStorage : null;
  } catch {
    return null;
  }
}

function purgeLegacyStoredKey() {
  try {
    if (typeof window !== 'undefined' && window.localStorage) {
      window.localStorage.removeItem(API_KEY_STORAGE_KEY);
      window.localStorage.removeItem(REMOTE_OPERATOR_TOKEN_KEY);
    }
  } catch {
    // Ignorar almacenamiento restringido
  }
}

/**
 * Obtiene la API Key activa (memoria o almacén de sesión).
 */
export function getApiKey() {
  if (inMemoryApiKey) return inMemoryApiKey;
  const store = sessionStore();
  if (store) {
    try {
      return store.getItem(API_KEY_STORAGE_KEY) || null;
    } catch {
      return null;
    }
  }
  return null;
}

/**
 * Establece la API Key activa en memoria y en el almacén de sesión; elimina cualquier copia heredada
 * de versiones anteriores que la guardaban en localStorage.
 */
export function setApiKey(key) {
  inMemoryApiKey = key ? key.trim() : null;
  purgeLegacyStoredKey();
  const store = sessionStore();
  if (store) {
    try {
      if (inMemoryApiKey) {
        store.setItem(API_KEY_STORAGE_KEY, inMemoryApiKey);
      } else {
        store.removeItem(API_KEY_STORAGE_KEY);
      }
    } catch {
      // Ignorar fallos de cuota o almacenamiento restringido
    }
  }
}

/**
 * Elimina las credenciales almacenadas.
 */
export function clearApiKey() {
  setApiKey(null);
}

/**
 * Indica si el cliente dispone de una clave de autenticación configurada.
 */
export function hasApiKey() {
  return Boolean(getApiKey());
}

/**
 * Obtiene el token de operador remoto (X-Remote-Operator-Token, solo alcance 'total' para Full Access).
 * Vive únicamente en memoria / sessionStorage, nunca en localStorage.
 */
export function getRemoteOperatorToken() {
  if (inMemoryRemoteOperatorToken) return inMemoryRemoteOperatorToken;
  const store = sessionStore();
  if (store) {
    try {
      return store.getItem(REMOTE_OPERATOR_TOKEN_KEY) || null;
    } catch {
      return null;
    }
  }
  return null;
}

export function setRemoteOperatorToken(token) {
  inMemoryRemoteOperatorToken = token ? String(token).trim() : null;
  purgeLegacyStoredKey();
  const store = sessionStore();
  if (store) {
    try {
      if (inMemoryRemoteOperatorToken) {
        store.setItem(REMOTE_OPERATOR_TOKEN_KEY, inMemoryRemoteOperatorToken);
      } else {
        store.removeItem(REMOTE_OPERATOR_TOKEN_KEY);
      }
    } catch {
      // Ignorar fallos de cuota o almacenamiento restringido
    }
  }
}

export function clearRemoteOperatorToken() {
  setRemoteOperatorToken(null);
}

export function isRemoteAuthActive() {
  return remoteSessionActive;
}

export function setRemoteAuthActive(active) {
  remoteSessionActive = Boolean(active);
}

/** Registra o limpia un cliente de túnel E2E (`RelayTunnelClient`) para enrutar HTTP y WS cifrados. */
export function setRelayTunnelClient(tunnelClient) {
  activeRelayTunnel = tunnelClient || null;
  if (activeRelayTunnel) remoteSessionActive = true;
}

export function getRelayTunnelClient() {
  return activeRelayTunnel;
}

export function _resetRemoteAuthStateForTests() {
  inMemoryRemoteOperatorToken = null;
  remoteSessionActive = false;
  inflightRemoteRefresh = null;
  activeRelayTunnel = null;
}

function isAuthBootstrapOrRefreshUrl(url) {
  const s = String(url || '');
  return (
    s.includes('/v1/remote/token/refresh') ||
    s.includes('/v1/remote/pair/') ||
    s.includes('/v1/remote/logout') ||
    s.includes('/v1/auth/login') ||
    s.includes('/v1/auth/refresh') ||
    s.includes('/v1/auth/logout')
  );
}

function dispatchWindowEvent(name, detail) {
  if (typeof window !== 'undefined' && typeof window.dispatchEvent === 'function') {
    window.dispatchEvent(new CustomEvent(name, { detail }));
  }
}

/**
 * Refresco single-flight del JWT remoto: evita rotar dos veces en paralelo un refresh token de un solo uso.
 * Devuelve { status: 'ok' | 'paused' | 'failed', response }.
 */
export async function refreshRemoteTokenSingleFlight() {
  if (inflightRemoteRefresh) return inflightRemoteRefresh;
  inflightRemoteRefresh = (async () => {
    try {
      const res = await fetch(`${API_BASE}/remote/token/refresh`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
      if (res.ok) {
        remoteSessionActive = true;
        return { status: 'ok', response: res };
      }
      if (res.status === 503) {
        return { status: 'paused', response: res };
      }
      return { status: 'failed', response: res };
    } catch {
      return { status: 'failed', response: null };
    } finally {
      inflightRemoteRefresh = null;
    }
  })();
  return inflightRemoteRefresh;
}

/**
 * Envoltorio centralizado para peticiones HTTP con inyección automática de autenticación,
 * refresco transparente de JWT remoto en 401 y cabecera opt-in X-Remote-Operator-Token para Full Access.
 */
export async function authFetch(url, options = {}) {
  const {
    _skipRefresh = false,
    includeRemoteOperatorToken = false,
    remoteOperatorToken = null,
    ...fetchOpts
  } = options || {};

  const buildHeaders = () => {
    const headers = new Headers(fetchOpts.headers || {});
    const key = getApiKey();
    if (key) {
      if (!headers.has('X-API-Key')) headers.set('X-API-Key', key);
      if (!headers.has('Authorization')) headers.set('Authorization', `Bearer ${key}`);
    }
    if (remoteOperatorToken || includeRemoteOperatorToken) {
      const opTok = remoteOperatorToken || getRemoteOperatorToken();
      if (opTok && !headers.has('X-Remote-Operator-Token')) {
        headers.set('X-Remote-Operator-Token', opTok);
      }
    }
    if (!headers.has('Content-Type') && fetchOpts.body && typeof fetchOpts.body === 'string') {
      headers.set('Content-Type', 'application/json');
    }
    return headers;
  };

  const requestInit = {
    ...fetchOpts,
    credentials: fetchOpts.credentials ?? 'same-origin',
    headers: buildHeaders(),
  };

  // Si hay un túnel E2E sobre relay activo, enrutar toda llamada /v1/* cifrada de extremo a extremo
  if (activeRelayTunnel && String(url || '').startsWith(API_BASE)) {
    const res = await activeRelayTunnel.request(url, requestInit);
    if (res.status === 503) {
      dispatchWindowEvent('praxeon:remote-paused', { url, status: 503, timestamp: Date.now() });
    } else if (res.status === 401) {
      dispatchWindowEvent('praxeon:remote-revoked', { url, status: 401, timestamp: Date.now() });
    }
    return res;
  }

  let res = await fetch(url, requestInit);

  // Refresco transparente de JWT remoto cuando caduca el access token (15 min) manteniendo cookies HttpOnly
  if (
    res.status === 401 &&
    !_skipRefresh &&
    !isAuthBootstrapOrRefreshUrl(url) &&
    (remoteSessionActive || !getApiKey())
  ) {
    const refresh = await refreshRemoteTokenSingleFlight();
    if (refresh.status === 'ok') {
      res = await fetch(url, { ...requestInit, headers: buildHeaders() });
    } else if (refresh.status === 'paused') {
      dispatchWindowEvent('praxeon:remote-paused', { url, status: 503, timestamp: Date.now() });
      return refresh.response || res;
    } else if (remoteSessionActive) {
      remoteSessionActive = false;
      dispatchWindowEvent('praxeon:remote-revoked', { url, status: 401, timestamp: Date.now() });
    }
  }

  if (res.status === 503 && (remoteSessionActive || String(url || '').includes('/v1/remote/'))) {
    dispatchWindowEvent('praxeon:remote-paused', { url, status: 503, timestamp: Date.now() });
  }

  // 401 = credencial ausente o inválida. Un 403 con clave ya enviada es un permiso denegado (no se arregla pidiendo la clave otra vez).
  if (res.status === 401 || (res.status === 403 && !getApiKey() && !remoteSessionActive)) {
    dispatchWindowEvent('praxeon:unauthorized', {
      url,
      status: res.status,
      timestamp: Date.now(),
    });
  }
  return res;
}

/**
 * Consulta la identidad y el alcance actual (/v1/auth/me).
 * Nunca lanza en 401/503 para que la app pueda enrutar entre escritorio, PWA remota y emparejamiento.
 */
export async function fetchMe() {
  try {
    const res = await authFetch(`${API_BASE}/auth/me`);
    if (res.ok) {
      const json = await res.json();
      const data = json?.data || null;
      if (data?.remote === true) setRemoteAuthActive(true);
      return { ok: true, status: res.status, data };
    }
    let detail = `HTTP ${res.status}`;
    try {
      const errJson = await res.json();
      detail = errJson?.detail || detail;
    } catch { /* cuerpo no JSON */ }
    return { ok: false, status: res.status, data: null, detail };
  } catch (err) {
    return { ok: false, status: 0, data: null, detail: err?.message || 'Sin conexión con el servidor' };
  }
}

/**
 * Lista de solo lectura de todos los workspaces conocidos (favoritos, recientes y activo).
 */
export async function fetchKnownWorkspaces() {
  const res = await authFetch(`${API_BASE}/workspace/known`);
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      detail = (await res.json()).detail || detail;
    } catch { /* no JSON */ }
    throw new Error(typeof detail === 'string' ? detail : JSON.stringify(detail));
  }
  const json = await res.json();
  return Array.isArray(json?.data) ? json.data : [];
}

export async function fetchHealth() {
  try {
    const res = await authFetch(`${API_BASE}/health`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } catch (err) {
    return { data: { status: 'offline', error: err.message } };
  }
}

export async function fetchMetrics() {
  try {
    const res = await authFetch(`${API_BASE}/metrics`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } catch {
    return null;
  }
}

export async function fetchSessions(workspace = null) {
  try {
    const url = workspace
      ? `${API_BASE}/sessions?workspace=${encodeURIComponent(workspace)}`
      : `${API_BASE}/sessions`;
    const res = await authFetch(url);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } catch (err) {
    console.warn('[PRAXEON API] Backend unreachable, fallback to local sessions:', err);
    return null;
  }
}

export async function fetchSession(sessionId) {
  try {
    const res = await authFetch(`${API_BASE}/sessions/${sessionId}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } catch {
    return null;
  }
}

export async function fetchSessionContextStats(sessionId) {
  try {
    const res = await authFetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/context-stats`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } catch {
    return null;
  }
}

export async function exportSession(sessionId) {
  const res = await authFetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/export`);
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function createSession(goal, sessionId = null) {
  const payload = { goal };
  if (sessionId) payload.session_id = sessionId;
  const res = await authFetch(`${API_BASE}/sessions`, {
    method: 'POST',
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function deleteSession(sessionId) {
  let res = await authFetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}`, {
    method: 'DELETE',
  });
  if (res.status === 405) {
    res = await authFetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/delete`, {
      method: 'POST',
    });
  }
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function clearSessions(onlyCompleted = true, excludeSessionId = null) {
  let url = `${API_BASE}/sessions?only_completed=${onlyCompleted}`;
  if (excludeSessionId) {
    url += `&exclude_session_id=${encodeURIComponent(excludeSessionId)}`;
  }
  let res = await authFetch(url, {
    method: 'DELETE',
  });
  if (res.status === 405) {
    let fallbackUrl = `${API_BASE}/sessions/clear?only_completed=${onlyCompleted}`;
    if (excludeSessionId) {
      fallbackUrl += `&exclude_session_id=${encodeURIComponent(excludeSessionId)}`;
    }
    res = await authFetch(fallbackUrl, {
      method: 'POST',
    });
  }
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function proposeAction(sessionId, proposal, options = {}) {
  const res = await authFetch(`${API_BASE}/sessions/${sessionId}/actions`, {
    method: 'POST',
    body: JSON.stringify(proposal),
    includeRemoteOperatorToken: Boolean(options?.includeRemoteOperatorToken),
    remoteOperatorToken: options?.remoteOperatorToken || null,
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function fetchDecisionDetail(decisionId) {
  try {
    const res = await authFetch(`${API_BASE}/decisions/${decisionId}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } catch {
    return null;
  }
}

export async function fetchDecisions(sessionId = null, limit = 150) {
  try {
    const url = sessionId
      ? `${API_BASE}/decisions?session_id=${encodeURIComponent(sessionId)}&limit=${limit}`
      : `${API_BASE}/decisions?limit=${limit}`;
    const res = await authFetch(url);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } catch (err) {
    console.warn('[PRAXEON API] Error fetching decisions:', err);
    return null;
  }
}

export async function fetchSessionDecisions(sessionId) {
  try {
    const res = await authFetch(`${API_BASE}/sessions/${sessionId}/decisions`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } catch (err) {
    console.warn('[PRAXEON API] Error fetching session decisions:', err);
    return null;
  }
}

export async function confirmDecision(decisionId, approved = true, reason = '', operatorId = 'operator_admin', role = 'operator', options = {}) {
  const payload = {
    approved,
    reason: reason || (approved ? 'Authorized from Decision Inspector' : 'Rechazado por operador'),
    operator_id: operatorId,
    role: role,
  };
  if (options?.rememberScope && options.rememberScope !== 'once') {
    payload.remember_scope = options.rememberScope;
  }
  const res = await authFetch(`${API_BASE}/decisions/${decisionId}/confirm`, {
    method: 'POST',
    body: JSON.stringify(payload),
    includeRemoteOperatorToken: Boolean(options?.includeRemoteOperatorToken),
    remoteOperatorToken: options?.remoteOperatorToken || null,
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function fetchApprovalRules({ scope = null, workspace = null, chatId = null } = {}) {
  try {
    const params = new URLSearchParams();
    if (scope) params.set('scope', scope);
    if (workspace) params.set('workspace', workspace);
    if (chatId) params.set('chat_id', chatId);
    const qs = params.toString();
    const res = await authFetch(`${API_BASE}/approval-rules${qs ? `?${qs}` : ''}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } catch (err) {
    console.warn('[PRAXEON API] Error fetching approval rules:', err);
    return null;
  }
}

export async function revokeApprovalRule(ruleId) {
  const res = await authFetch(`${API_BASE}/approval-rules/${encodeURIComponent(ruleId)}`, {
    method: 'DELETE',
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function clearApprovalRules({ scope = null, workspace = null, chatId = null } = {}) {
  const params = new URLSearchParams();
  if (scope) params.set('scope', scope);
  if (workspace) params.set('workspace', workspace);
  if (chatId) params.set('chat_id', chatId);
  const qs = params.toString();
  const res = await authFetch(`${API_BASE}/approval-rules${qs ? `?${qs}` : ''}`, {
    method: 'DELETE',
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function rejectDecision(decisionId, reason = 'Rechazado por operador', operatorId = 'operator_admin', role = 'operator') {
  const res = await authFetch(`${API_BASE}/decisions/${decisionId}/reject`, {
    method: 'POST',
    body: JSON.stringify({
      reason: reason || 'Rechazado por operador',
      operator_id: operatorId,
      role: role,
    }),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function executeDecision(decisionId, capability = null, operatorId = 'operator_admin', role = 'operator', options = {}) {
  const capToken = capability?.token || capability;
  const payload = {
    capability_token: capToken || undefined,
    operator_id: operatorId,
    role: role,
  };
  const res = await authFetch(`${API_BASE}/decisions/${decisionId}/execute`, {
    method: 'POST',
    body: JSON.stringify(payload),
    includeRemoteOperatorToken: Boolean(options?.includeRemoteOperatorToken),
    remoteOperatorToken: options?.remoteOperatorToken || null,
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function fetchEvents(sessionId, page = 1, pageSize = 50, afterSequence = null) {
  try {
    let url = `${API_BASE}/sessions/${sessionId}/events?page=${page}&page_size=${pageSize}`;
    if (afterSequence !== null) url += `&after_sequence=${afterSequence}`;
    const res = await authFetch(url);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } catch {
    return null;
  }
}

/** Todos los eventos de una sesión (más antiguo primero), paginando con after_sequence. */
export async function fetchAllEvents(sessionId, maxPages = 20) {
  const all = [];
  let after = 0;
  for (let page = 0; page < maxPages; page += 1) {
    try {
      const res = await authFetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/events?after_sequence=${after}&limit=1000`);
      if (!res.ok) break;
      const data = (await res.json()).data || {};
      all.push(...(data.events || []));
      if (!data.has_more || data.latest_sequence <= after) break;
      after = data.latest_sequence;
    } catch {
      break;
    }
  }
  return all;
}

/**
 * Solicita al servidor un ticket efímero de streaming para una sesión.
 */
export async function fetchWebSocketTicket(sessionId) {
  try {
    const res = await authFetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/ws-ticket`, {
      method: 'POST',
    });
    if (res.ok) {
      return await res.json();
    }
    return null;
  } catch (err) {
    console.warn('[PRAXEON API] Error obteniendo ticket de streaming WebSocket:', err);
    return null;
  }
}

/**
 * Establece conexión WebSocket con el canal de streaming de la sesión.
 * Soporta gap recovery transparente pasando after_sequence y autenticación por ticket efímero.
 */
export function createWebSocketStream(sessionId, onMessage, onStatusChange, getLastSequence = () => 0) {
  if (activeRelayTunnel) {
    let closedManually = false;
    let streamHandle = null;
    const openTunnelStream = () => {
      if (closedManually) return;
      const lastSeq = typeof getLastSequence === 'function' ? (getLastSequence() || 0) : (getLastSequence || 0);
      onStatusChange?.('connecting');
      streamHandle = activeRelayTunnel.openStream(
        `/v1/sessions/${encodeURIComponent(sessionId)}/stream?after_sequence=${lastSeq}`,
        {
          onOpen: () => {
            onStatusChange?.('connected');
            const latestSeq = typeof getLastSequence === 'function' ? (getLastSequence() || 0) : (getLastSequence || 0);
            streamHandle?.send({ action: 'sync', after_sequence: latestSeq });
          },
          onMessage: (text) => {
            try {
              onMessage?.(JSON.parse(text));
            } catch (e) {
              console.error('[E2E WS Parse Error]', e);
            }
          },
          onClose: (code, reason) => {
            const low = String(reason || '').toLowerCase();
            if (code === 1008 && low.includes('revocad')) {
              onStatusChange?.('revoked', { code, reason });
              dispatchWindowEvent('praxeon:remote-revoked', { sessionId, code, reason, timestamp: Date.now() });
              return;
            }
            if (code === 1008 && low.includes('pausad')) {
              onStatusChange?.('paused', { code, reason });
              dispatchWindowEvent('praxeon:remote-paused', { sessionId, code, reason, timestamp: Date.now() });
            } else {
              onStatusChange?.('disconnected', { code, reason });
            }
          },
        },
      );
    };
    openTunnelStream();
    return {
      send: (msg) => streamHandle?.send(msg),
      reconnectNow: () => {
        streamHandle?.close(1000, 'reconnect');
        openTunnelStream();
      },
      close: () => {
        closedManually = true;
        streamHandle?.close(1000, 'manual_close');
      },
    };
  }

  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  let ws = null;
  let isClosedManually = false;
  let reconnectTimer = null;
  let backoffMs = 2000;

  async function connect() {
    if (isClosedManually) return;
    try {
      const lastSeq = typeof getLastSequence === 'function' ? (getLastSequence() || 0) : (getLastSequence || 0);
      let wsUrl = `${protocol}//${window.location.host}/v1/sessions/${encodeURIComponent(sessionId)}/stream?after_sequence=${lastSeq}`;

      // Siempre intentar ticket efímero ligado a (device_id, session_id):
      // funciona tanto con API key local como con cookies HttpOnly remotas (y refresca JWT caducado vía authFetch)
      if (getApiKey() || isRemoteAuthActive()) {
        const ticketData = await fetchWebSocketTicket(sessionId);
        if (ticketData && ticketData.ticket) {
          wsUrl += `&ticket=${encodeURIComponent(ticketData.ticket)}`;
        }
      }

      if (isClosedManually) return;
      ws = new WebSocket(wsUrl);
      onStatusChange?.('connecting');

      ws.onopen = () => {
        backoffMs = 2000;
        onStatusChange?.('connected');
        // Usar siempre la secuencia más reciente al completar el handshake para gap recovery sin huecos
        const latestSeq = typeof getLastSequence === 'function' ? (getLastSequence() || 0) : (getLastSequence || 0);
        ws.send(JSON.stringify({ action: 'sync', after_sequence: latestSeq }));
      };

      ws.onmessage = (event) => {
        try {
          const data = JSON.parse(event.data);
          onMessage?.(data);
        } catch (e) {
          console.error('[WS Parse Error]', e, event.data);
        }
      };

      ws.onerror = (err) => {
        console.warn('[WS Error]', err);
        onStatusChange?.('error');
      };

      ws.onclose = (event) => {
        const code = event?.code;
        const reason = String(event?.reason || '');
        const lowReason = reason.toLowerCase();
        if (code === 1008 && lowReason.includes('revocad')) {
          onStatusChange?.('revoked', { code, reason });
          dispatchWindowEvent('praxeon:remote-revoked', { sessionId, code, reason, timestamp: Date.now() });
          return;
        }
        if (code === 1008 && lowReason.includes('pausad')) {
          onStatusChange?.('paused', { code, reason });
          dispatchWindowEvent('praxeon:remote-paused', { sessionId, code, reason, timestamp: Date.now() });
        } else {
          onStatusChange?.('disconnected', { code, reason });
        }
        if (!isClosedManually) {
          const wait = backoffMs;
          backoffMs = Math.min(15000, backoffMs * 2);
          reconnectTimer = setTimeout(connect, wait);
        }
      };
    } catch (e) {
      console.warn('[WS Connection Failed]', e);
      onStatusChange?.('failed');
      if (!isClosedManually) {
        const wait = backoffMs;
        backoffMs = Math.min(15000, backoffMs * 2);
        reconnectTimer = setTimeout(connect, wait);
      }
    }
  }

  connect();

  return {
    send: (msg) => {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(typeof msg === 'string' ? msg : JSON.stringify(msg));
      }
    },
    reconnectNow: () => {
      if (isClosedManually) return;
      if (reconnectTimer) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
      backoffMs = 2000;
      const prev = ws;
      ws = null;
      if (prev) {
        prev.onopen = null;
        prev.onmessage = null;
        prev.onerror = null;
        prev.onclose = null;
        try { prev.close(); } catch { /* noop */ }
      }
      connect();
    },
    close: () => {
      isClosedManually = true;
      if (reconnectTimer) clearTimeout(reconnectTimer);
      if (ws) ws.close();
    },
  };
}

export async function runMission(missionConfig, options = {}) {
  const isFullAccess = String(missionConfig?.execution_mode || '').toLowerCase() === 'full_access';
  const res = await authFetch(`${API_BASE}/sessions/run`, {
    method: 'POST',
    body: JSON.stringify(missionConfig),
    includeRemoteOperatorToken: Boolean(isFullAccess || options?.includeRemoteOperatorToken),
    remoteOperatorToken: options?.remoteOperatorToken || null,
  });
  if (!res.ok) {
    const body = await res.text();
    if (res.status === 429 || res.status === 403 || res.status === 503) {
      let detail = body;
      try { detail = JSON.parse(body).detail || body; } catch { /* no es JSON */ }
      throw new Error(String(detail));
    }
    throw new Error(`HTTP ${res.status}: ${body}`);
  }
  return await res.json();
}

/**
 * Libera explícitamente el proceso CLI caliente asociado a un hilo de chat (`chat_id`) si está ocioso (R-082).
 * Best-effort: nunca falla la interfaz si el servidor está offline o no había proceso caliente.
 */
export async function releaseChatCli(chatId) {
  const cleanId = typeof chatId === 'string' ? chatId.trim() : '';
  if (!cleanId) return null;
  try {
    const res = await authFetch(`${API_BASE}/chats/${encodeURIComponent(cleanId)}/cli`, {
      method: 'DELETE',
    });
    if (!res.ok) return null;
    return await res.json();
  } catch {
    return null;
  }
}

export async function pauseMission(sessionId) {
  const res = await authFetch(`${API_BASE}/sessions/${sessionId}/pause`, {
    method: 'POST',
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function resumeMission(sessionId) {
  const res = await authFetch(`${API_BASE}/sessions/${sessionId}/resume`, {
    method: 'POST',
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function stopMission(sessionId) {
  const res = await authFetch(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}/stop`, {
    method: 'POST',
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function fetchContext(workspaceRoot = null) {
  try {
    const url = workspaceRoot ? `${API_BASE}/context?workspace_root=${encodeURIComponent(workspaceRoot)}` : `${API_BASE}/context`;
    const res = await authFetch(url);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } catch {
    return null;
  }
}

export async function fetchProviders() {
  try {
    const res = await authFetch(`${API_BASE}/providers`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } catch (err) {
    console.warn('Error fetching dynamic providers catalog:', err);
    return null;
  }
}

export async function fetchProviderModels({ provider = null, refresh = false, autoRefresh = true } = {}) {
  try {
    const params = new URLSearchParams();
    if (provider) params.set('provider', provider);
    if (refresh) params.set('refresh', 'true');
    if (!autoRefresh) params.set('auto_refresh', 'false');
    const qs = params.toString();
    const res = await authFetch(`${API_BASE}/providers/models${qs ? `?${qs}` : ''}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } catch (err) {
    console.warn('Error fetching provider models catalog:', err);
    return null;
  }
}

export async function refreshProviderModels({ provider = null, force = true, apiKey = null, baseUrl = null } = {}) {
  try {
    const payload = { force: Boolean(force) };
    if (provider) payload.provider = provider;
    if (apiKey && String(apiKey).trim()) payload.api_key = String(apiKey).trim();
    if (baseUrl && String(baseUrl).trim()) payload.base_url = String(baseUrl).trim();
    const res = await authFetch(`${API_BASE}/providers/models/refresh`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      const errData = await res.json().catch(() => ({}));
      throw new Error(errData.detail || `HTTP ${res.status}`);
    }
    return await res.json();
  } catch (err) {
    console.warn('Error refreshing provider models:', err);
    return { error: err.message || 'No se pudieron actualizar los modelos.' };
  }
}

// ==========================================
// AGENTS REST API (PRAXEON 1.0)
// ==========================================

export async function fetchAgents(params = {}) {
  const query = new URLSearchParams();
  if (params.status) query.set('status', params.status);
  if (params.role) query.set('role', params.role);
  if (params.capability) query.set('capability', params.capability);
  if (params.skill) query.set('skill', params.skill);
  if (params.tag) query.set('tag', params.tag);
  const qStr = query.toString();
  const url = qStr ? `${API_BASE}/agents?${qStr}` : `${API_BASE}/agents`;
  const res = await authFetch(url);
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function fetchAgentDetail(agentId) {
  const res = await authFetch(`${API_BASE}/agents/${encodeURIComponent(agentId)}`);
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function createAgent(agentData) {
  const res = await authFetch(`${API_BASE}/agents`, {
    method: 'POST',
    body: JSON.stringify(agentData),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function updateAgent(agentId, updates) {
  const res = await authFetch(`${API_BASE}/agents/${encodeURIComponent(agentId)}`, {
    method: 'PATCH',
    body: JSON.stringify(updates),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function deleteAgent(agentId, hardDelete = false) {
  const url = `${API_BASE}/agents/${encodeURIComponent(agentId)}${hardDelete ? '?hard_delete=true' : ''}`;
  const res = await authFetch(url, { method: 'DELETE' });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function createAgentVersion(agentId, versionData) {
  const res = await authFetch(`${API_BASE}/agents/${encodeURIComponent(agentId)}/versions`, {
    method: 'POST',
    body: JSON.stringify(versionData),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function fetchAgentVersions(agentId) {
  const res = await authFetch(`${API_BASE}/agents/${encodeURIComponent(agentId)}/versions`);
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

// ==========================================
// WORKFLOWS REST API (PRAXEON 1.0)
// ==========================================

export async function fetchWorkflows() {
  const res = await authFetch(`${API_BASE}/workflows`);
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

// Ejecuciones de workflow (incluidas las de misiones gobernadas por un workflow)
export async function getWorkflowExecution(executionId) {
  const res = await authFetch(`${API_BASE}/workflows/executions/${encodeURIComponent(executionId)}`);
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function approveExecutionNode(executionId, nodeId, approved = true, comment = '', options = {}) {
  const res = await authFetch(
    `${API_BASE}/workflows/executions/${encodeURIComponent(executionId)}/nodes/${encodeURIComponent(nodeId)}/approve`,
    {
      method: 'POST',
      body: JSON.stringify({ approved, comment }),
      includeRemoteOperatorToken: Boolean(options?.includeRemoteOperatorToken),
      remoteOperatorToken: options?.remoteOperatorToken || null,
    }
  );
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

// Decisión del operador sobre un nodo fallido: 'retry' | 'skip' | 'abort'
export async function resolveFailedNode(executionId, nodeId, action, options = {}) {
  const res = await authFetch(
    `${API_BASE}/workflows/executions/${encodeURIComponent(executionId)}/nodes/${encodeURIComponent(nodeId)}/resolve`,
    {
      method: 'POST',
      body: JSON.stringify({ action }),
      includeRemoteOperatorToken: Boolean(options?.includeRemoteOperatorToken),
      remoteOperatorToken: options?.remoteOperatorToken || null,
    }
  );
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

// Activa/desactiva un workflow: solo los activos pueden gobernar una tarea
// ---------------------------------------------------------------- workspace del proyecto
async function workspaceCall(path, options) {
  const res = await authFetch(`${API_BASE}/workspace${path}`, options);
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      detail = (await res.json()).detail || detail;
    } catch { /* cuerpo no JSON */ }
    throw new Error(detail);
  }
  return (await res.json()).data;
}

// Avisa a todos los componentes que muestran el workspace de que ha cambiado.
async function workspaceMutation(path, options) {
  const data = await workspaceCall(path, options);
  if (typeof window !== 'undefined') window.dispatchEvent(new CustomEvent('praxeon:workspace-changed', { detail: data }));
  return data;
}

export const fetchWorkspace = () => workspaceCall('');
export const selectWorkspace = (path) => workspaceMutation('', { method: 'PUT', body: JSON.stringify({ path }) });
export const clearWorkspace = () => workspaceMutation('', { method: 'DELETE' });
export const pinWorkspace = (path, pinned = true) => workspaceMutation('/pin', { method: 'POST', body: JSON.stringify({ path, pinned }) });
export const aliasWorkspace = (path, alias) => workspaceMutation('/alias', { method: 'POST', body: JSON.stringify({ path, alias }) });
export const forgetWorkspace = (path) => workspaceMutation('/forget', { method: 'POST', body: JSON.stringify({ path }) });
export const validateWorkspacePath = (path) => workspaceCall(`/validate?path=${encodeURIComponent(path)}`);
export const browseWorkspace = (path = '', showHidden = false) =>
  workspaceCall(`/browse?path=${encodeURIComponent(path)}&show_hidden=${showHidden}`);

// Selector de carpetas nativo (solo en la app de escritorio); null si no está disponible o se cancela.
export function canPickFolderNatively() {
  return typeof window !== 'undefined' && typeof window.pywebview?.api?.pick_folder === 'function';
}
export async function pickFolderNatively(start = '') {
  if (!canPickFolderNatively()) return null;
  return (await window.pywebview.api.pick_folder(start)) || null;
}

export async function setWorkflowActive(workflowId, active) {
  const action = active ? 'activate' : 'deactivate';
  const res = await authFetch(`${API_BASE}/workflows/${encodeURIComponent(workflowId)}/${action}`, { method: 'POST' });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function createWorkflow(workflowData) {
  const res = await authFetch(`${API_BASE}/workflows`, {
    method: 'POST',
    body: JSON.stringify(workflowData),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function getWorkflowDetail(workflowId) {
  const res = await authFetch(`${API_BASE}/workflows/${encodeURIComponent(workflowId)}`);
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function addWorkflowNode(workflowId, nodeData) {
  const res = await authFetch(`${API_BASE}/workflows/${encodeURIComponent(workflowId)}/nodes`, {
    method: 'POST',
    body: JSON.stringify(nodeData),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function updateWorkflowNodePosition(workflowId, nodeId, x, y) {
  const res = await authFetch(`${API_BASE}/workflows/${encodeURIComponent(workflowId)}/nodes/${encodeURIComponent(nodeId)}/position`, {
    method: 'PUT',
    body: JSON.stringify({ x, y }),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function deleteWorkflowNode(workflowId, nodeId) {
  const res = await authFetch(`${API_BASE}/workflows/${encodeURIComponent(workflowId)}/nodes/${encodeURIComponent(nodeId)}`, {
    method: 'DELETE',
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function updateWorkflowNode(workflowId, nodeId, nodeData) {
  const res = await authFetch(`${API_BASE}/workflows/${encodeURIComponent(workflowId)}/nodes/${encodeURIComponent(nodeId)}`, {
    method: 'PUT',
    body: JSON.stringify(nodeData),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function connectWorkflowNodes(workflowId, edgeData) {
  const res = await authFetch(`${API_BASE}/workflows/${encodeURIComponent(workflowId)}/edges`, {
    method: 'POST',
    body: JSON.stringify(edgeData),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function updateWorkflowEdge(workflowId, edgeId, edgeData) {
  const res = await authFetch(`${API_BASE}/workflows/${encodeURIComponent(workflowId)}/edges/${encodeURIComponent(edgeId)}`, {
    method: 'PUT',
    body: JSON.stringify(edgeData),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function deleteWorkflowEdge(workflowId, edgeId) {
  const res = await authFetch(`${API_BASE}/workflows/${encodeURIComponent(workflowId)}/edges/${encodeURIComponent(edgeId)}`, {
    method: 'DELETE',
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function validateWorkflow(workflowId) {
  const res = await authFetch(`${API_BASE}/workflows/${encodeURIComponent(workflowId)}/validate`, {
    method: 'POST',
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function executeWorkflow(workflowId, maxSteps = 100) {
  const res = await authFetch(`${API_BASE}/workflows/${encodeURIComponent(workflowId)}/execute?max_steps=${maxSteps}`, {
    method: 'POST',
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function stepWorkflow(workflowId) {
  const res = await authFetch(`${API_BASE}/workflows/${encodeURIComponent(workflowId)}/step`, {
    method: 'POST',
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function backtrackWorkflow(workflowId, targetNodeId) {
  const res = await authFetch(`${API_BASE}/workflows/${encodeURIComponent(workflowId)}/backtrack`, {
    method: 'POST',
    body: JSON.stringify({ target_node_id: targetNodeId }),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function resetWorkflow(workflowId) {
  const res = await authFetch(`${API_BASE}/workflows/${encodeURIComponent(workflowId)}/reset`, {
    method: 'POST',
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function approveWorkflowNode(workflowId, nodeId, approved = true, comment = '') {
  const res = await authFetch(`${API_BASE}/workflows/${encodeURIComponent(workflowId)}/nodes/${encodeURIComponent(nodeId)}/approve`, {
    method: 'POST',
    body: JSON.stringify({ approved, comment }),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function fetchCanonicalTemplates() {
  const res = await authFetch(`${API_BASE}/workflows/templates/canonical`);
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

export async function instantiateCanonicalTemplate(templateKey, name = null) {
  const url = name 
    ? `${API_BASE}/workflows/templates/${encodeURIComponent(templateKey)}/instantiate?name=${encodeURIComponent(name)}`
    : `${API_BASE}/workflows/templates/${encodeURIComponent(templateKey)}/instantiate`;
  const res = await authFetch(url, {
    method: 'POST',
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}




// ---------------------------------------------------------------- servidores MCP (herramientas externas)
async function mcpCall(path, options) {
  const res = await authFetch(`${API_BASE}/mcp${path}`, options);
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail || body);
    } catch { /* cuerpo no JSON */ }
    throw new Error(detail);
  }
  return (await res.json()).data;
}

const enc = encodeURIComponent;
const jsonBody = (method, body) => ({ method, body: JSON.stringify(body) });

export const fetchMcpServers = () => mcpCall('/servers');
export const saveMcpServer = (name, config) => mcpCall(`/servers/${enc(name)}`, jsonBody('PUT', config));
export const deleteMcpServer = (name) => mcpCall(`/servers/${enc(name)}`, { method: 'DELETE' });
export const enableMcpServer = (name) => mcpCall(`/servers/${enc(name)}/enable`, { method: 'POST' });
export const disableMcpServer = (name) => mcpCall(`/servers/${enc(name)}/disable`, { method: 'POST' });
export const restartMcpServer = (name) => mcpCall(`/servers/${enc(name)}/restart`, { method: 'POST' });
export const approveMcpServer = (name, toolsHash) => mcpCall(`/servers/${enc(name)}/approve`, jsonBody('POST', { tools_hash: toolsHash }));
export const setMcpToolOverride = (name, tool, override) =>
  mcpCall(`/servers/${enc(name)}/tools/${enc(tool)}`, jsonBody('PUT', override));

// ---------------------------------------------------------------- skills (SKILL.md)
async function skillsCall(path, options) {
  const res = await authFetch(`${API_BASE}/skills${path}`, options);
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail || body);
    } catch { /* cuerpo no JSON */ }
    throw new Error(detail);
  }
  return (await res.json()).data;
}

export const fetchSkills = () => skillsCall('');
export const fetchSkill = (name) => skillsCall(`/${encodeURIComponent(name)}`);
export const openSkillsFolder = (scope = 'user') => skillsCall(`/open-folder?scope=${scope}`, { method: 'POST' });
export const setSkillEnabled = (name, enabled) => skillsCall(`/${encodeURIComponent(name)}/${enabled ? 'enable' : 'disable'}`, { method: 'POST' });

// ---------------------------------------------------------------- acceso a internet de los agentes
async function webCall(path, options) {
  const res = await authFetch(`${API_BASE}/web${path}`, options);
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail || body);
    } catch { /* cuerpo no JSON */ }
    throw new Error(detail);
  }
  return (await res.json()).data;
}

export const fetchWebSettings = () => webCall('/settings');
export const saveWebSettings = (patch) => webCall('/settings', { method: 'PUT', body: JSON.stringify(patch) });
export const testWebSearch = () => webCall('/test', { method: 'POST' });

// ---------------------------------------------------------------- bots programables Praxis (RQ-011)
async function praxisCall(path, options = {}) {
  const { includeRemoteOperatorToken = false, remoteOperatorToken = null, ...fetchOpts } = options || {};
  const res = await authFetch(`${API_BASE}/praxis${path}`, {
    ...fetchOpts,
    includeRemoteOperatorToken,
    remoteOperatorToken,
  });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail || body);
    } catch { /* cuerpo no JSON */ }
    throw new Error(detail);
  }
  return (await res.json()).data;
}

export function fetchPraxisBots({ workspace = null, enabled = null } = {}) {
  const params = new URLSearchParams();
  if (workspace) params.set('workspace', workspace);
  if (enabled !== null && enabled !== undefined) params.set('enabled', String(Boolean(enabled)));
  const qs = params.toString();
  return praxisCall(qs ? `?${qs}` : '');
}

export const fetchPraxisBot = (botId, runsLimit = 20) =>
  praxisCall(`/${encodeURIComponent(botId)}?runs_limit=${runsLimit}`);

export const createPraxisBot = (payload, options = {}) =>
  praxisCall('', { method: 'POST', body: JSON.stringify(payload), ...options });

export const updatePraxisBot = (botId, payload, options = {}) =>
  praxisCall(`/${encodeURIComponent(botId)}`, { method: 'PATCH', body: JSON.stringify(payload), ...options });

export const togglePraxisBot = (botId, enabled, options = {}) =>
  praxisCall(`/${encodeURIComponent(botId)}/toggle`, { method: 'POST', body: JSON.stringify({ enabled: Boolean(enabled) }), ...options });

export const runPraxisBotNow = (botId, options = {}) =>
  praxisCall(`/${encodeURIComponent(botId)}/run`, { method: 'POST', ...options });

export const deletePraxisBot = (botId, options = {}) =>
  praxisCall(`/${encodeURIComponent(botId)}`, { method: 'DELETE', ...options });

export const fetchPraxisRuns = (botId, limit = 30) =>
  praxisCall(`/${encodeURIComponent(botId)}/runs?limit=${limit}`);
