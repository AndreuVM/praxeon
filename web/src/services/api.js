/**
 * PRAXEON API & WebSocket Client
 * Conecta la UI React con el backend FastAPI (1.0-B).
 * Incluye gestión de autenticación, inyección de API Keys y handshake seguro para WebSockets.
 */

const API_BASE = '/v1';
const API_KEY_STORAGE_KEY = 'praxeon_api_key';

/**
 * Consume el token de sesión entregado por la app de escritorio en el fragmento (#token=...).
 * Se guarda solo en memoria y se borra de la URL (no se persiste en localStorage).
 */
function consumeTokenFromHash() {
  if (typeof window === 'undefined' || !window.location) return null;
  try {
    const match = /[#&]token=([^&]+)/.exec(window.location.hash || '');
    if (!match) return null;
    window.history.replaceState(null, '', window.location.pathname + window.location.search);
    return decodeURIComponent(match[1]);
  } catch {
    return null;
  }
}

let inMemoryApiKey = (typeof window !== 'undefined' && window.__PRAXEON_API_KEY__) || consumeTokenFromHash() || null;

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
 * Envoltorio centralizado para peticiones HTTP con inyección automática de autenticación.
 */
export async function authFetch(url, options = {}) {
  const headers = new Headers(options.headers || {});
  const key = getApiKey();
  if (key) {
    if (!headers.has('X-API-Key')) headers.set('X-API-Key', key);
    if (!headers.has('Authorization')) headers.set('Authorization', `Bearer ${key}`);
  }
  if (!headers.has('Content-Type') && options.body && typeof options.body === 'string') {
    headers.set('Content-Type', 'application/json');
  }

  const res = await fetch(url, { ...options, headers });

  // 401 = credencial ausente o inválida. Un 403 con clave ya enviada es un permiso denegado (no se arregla pidiendo la clave otra vez).
  if (res.status === 401 || (res.status === 403 && !key)) {
    if (typeof window !== 'undefined') {
      window.dispatchEvent(
        new CustomEvent('praxeon:unauthorized', {
          detail: { url, status: res.status, timestamp: Date.now() },
        })
      );
    }
  }
  return res;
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

export async function fetchSessions() {
  try {
    const res = await authFetch(`${API_BASE}/sessions`);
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

export async function proposeAction(sessionId, proposal) {
  const res = await authFetch(`${API_BASE}/sessions/${sessionId}/actions`, {
    method: 'POST',
    body: JSON.stringify(proposal),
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

export async function confirmDecision(decisionId, approved = true, reason = '', operatorId = 'operator_admin', role = 'operator') {
  const res = await authFetch(`${API_BASE}/decisions/${decisionId}/confirm`, {
    method: 'POST',
    body: JSON.stringify({
      approved,
      reason: reason || (approved ? 'Authorized from Decision Inspector' : 'Rechazado por operador'),
      operator_id: operatorId,
      role: role,
    }),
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

export async function executeDecision(decisionId, capability = null, operatorId = 'operator_admin', role = 'operator') {
  const capToken = capability?.token || capability;
  const payload = {
    capability_token: capToken || undefined,
    operator_id: operatorId,
    role: role,
  };
  const res = await authFetch(`${API_BASE}/decisions/${decisionId}/execute`, {
    method: 'POST',
    body: JSON.stringify(payload),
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
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  let ws = null;
  let isClosedManually = false;
  let reconnectTimer = null;

  async function connect() {
    try {
      const lastSeq = typeof getLastSequence === 'function' ? (getLastSequence() || 0) : (getLastSequence || 0);
      let wsUrl = `${protocol}//${window.location.host}/v1/sessions/${encodeURIComponent(sessionId)}/stream?after_sequence=${lastSeq}`;

      const key = getApiKey();
      if (key) {
        // Obtener ticket efímero de un solo uso para no exponer la API Key maestra en URLs ni logs
        const ticketData = await fetchWebSocketTicket(sessionId);
        if (ticketData && ticketData.ticket) {
          wsUrl += `&ticket=${encodeURIComponent(ticketData.ticket)}`;
        }
      }

      ws = new WebSocket(wsUrl);
      onStatusChange?.('connecting');

      ws.onopen = () => {
        onStatusChange?.('connected');
        // Mensaje de inicialización / sync compatible con el servidor
        ws.send(JSON.stringify({ action: 'sync', after_sequence: lastSeq }));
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

      ws.onclose = () => {
        onStatusChange?.('disconnected');
        if (!isClosedManually) {
          reconnectTimer = setTimeout(connect, 3000);
        }
      };
    } catch (e) {
      console.warn('[WS Connection Failed]', e);
      onStatusChange?.('failed');
    }
  }

  connect();

  return {
    send: (msg) => {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(typeof msg === 'string' ? msg : JSON.stringify(msg));
      }
    },
    close: () => {
      isClosedManually = true;
      if (reconnectTimer) clearTimeout(reconnectTimer);
      if (ws) ws.close();
    },
  };
}

export async function runMission(missionConfig) {
  const res = await authFetch(`${API_BASE}/sessions/run`, {
    method: 'POST',
    body: JSON.stringify(missionConfig),
  });
  if (!res.ok) {
    const body = await res.text();
    if (res.status === 429) {                       // límite de misiones concurrentes (FE-008): el servidor ya explica qué hacer
      let detail = body;
      try { detail = JSON.parse(body).detail || body; } catch { /* no es JSON */ }
      throw new Error(String(detail));
    }
    throw new Error(`HTTP ${res.status}: ${body}`);
  }
  return await res.json();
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

export async function approveExecutionNode(executionId, nodeId, approved = true, comment = '') {
  const res = await authFetch(
    `${API_BASE}/workflows/executions/${encodeURIComponent(executionId)}/nodes/${encodeURIComponent(nodeId)}/approve`,
    { method: 'POST', body: JSON.stringify({ approved, comment }) }
  );
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return await res.json();
}

// Decisión del operador sobre un nodo fallido: 'retry' | 'skip' | 'abort'
export async function resolveFailedNode(executionId, nodeId, action) {
  const res = await authFetch(
    `${API_BASE}/workflows/executions/${encodeURIComponent(executionId)}/nodes/${encodeURIComponent(nodeId)}/resolve`,
    { method: 'POST', body: JSON.stringify({ action }) }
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
