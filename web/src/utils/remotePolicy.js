/**
 * Reglas puras de la PWA móvil y acceso remoto (AR-05 · RM-006).
 * Sin dependencias de React ni del DOM para facilitar pruebas unitarias deterministas.
 */

const SCOPE_META = {
  ver: {
    scope: 'ver',
    canRead: true,
    canControl: false,
    canFullAccess: false,
    label: 'Solo lectura',
    shortLabel: 'Ver',
    tone: 'var(--muted)',
    description: 'Puedes consultar workspaces conocidos, sesiones, chat y decisiones en vivo sin modificar ni aprobar.',
  },
  controlar: {
    scope: 'controlar',
    canRead: true,
    canControl: true,
    canFullAccess: false,
    label: 'Control (sandbox)',
    shortLabel: 'Controlar',
    tone: 'var(--accent)',
    description: 'Puedes iniciar misiones en sandbox/auto, pausar, detener y aprobar decisiones o nodos de flujo.',
  },
  total: {
    scope: 'total',
    canRead: true,
    canControl: true,
    canFullAccess: true,
    label: 'Acceso total',
    shortLabel: 'Total',
    tone: 'var(--bad)',
    description: 'Paridad completa incluido Full Access con doble confirmación, token de operador y notificación inmediata en escritorio.',
  },
};

export function scopeCapabilities(scope) {
  const key = String(scope || 'ver').toLowerCase().trim();
  return SCOPE_META[key] || SCOPE_META.ver;
}

export function isLoopbackHost(hostname) {
  const host = String(hostname || '').toLowerCase().trim();
  return host === '' || host === 'localhost' || host === '127.0.0.1' || host === '::1' || host === '[::1]';
}

export function extractPairParam(search = '', hash = '') {
  try {
    const qs = new URLSearchParams(String(search || '').replace(/^\?/, ''));
    const fromSearch = qs.get('pair');
    if (fromSearch) return fromSearch;
    const hs = new URLSearchParams(String(hash || '').replace(/^#/, ''));
    const fromHash = hs.get('pair');
    if (fromHash) return fromHash;
  } catch {
    // parámetros mal formados
  }
  return null;
}

export function isMobileModeParam(search = '') {
  try {
    const qs = new URLSearchParams(String(search || '').replace(/^\?/, ''));
    const mode = String(qs.get('mode') || '').toLowerCase();
    return mode === 'mobile' || mode === 'remote' || mode === 'pwa';
  } catch {
    return false;
  }
}

/**
 * Decide qué carcasa de la aplicación debe montarse:
 * - 'remote-app': sesión remota emparejada (siempre bloqueada a la PWA móvil) o vista previa `?mode=mobile` autenticada.
 * - 'remote-pair': pantalla de emparejamiento QR/manual (origen externo sin autenticar o enlace `?pair=...`).
 * - 'remote-paused': acceso remoto pausado (503) en origen externo antes de cargar identidad.
 * - 'loading': esperando /v1/auth/me en origen externo o modo móvil explícito.
 * - 'desktop': aplicación de escritorio completa (intacta en localhost).
 */
export function resolveAppShellMode({
  authState = 'loading',
  authMe = null,
  hostname = 'localhost',
  search = '',
  hash = '',
} = {}) {
  const loopback = isLoopbackHost(hostname);
  const mobileRequested = isMobileModeParam(search);
  const hasPair = Boolean(extractPairParam(search, hash));

  if (authMe && authMe.remote === true) {
    return 'remote-app';
  }
  if (authState === 'paused') {
    return 'remote-paused';
  }
  if (hasPair && authState !== 'authenticated') {
    return 'remote-pair';
  }
  if (authState === 'unauthenticated') {
    return !loopback || mobileRequested || hasPair ? 'remote-pair' : 'desktop';
  }
  if (authState === 'authenticated') {
    return mobileRequested ? 'remote-app' : 'desktop';
  }
  // authState === 'loading'
  return !loopback || mobileRequested || hasPair ? 'loading' : 'desktop';
}

export function isDecisionFullAccess(decision, session) {
  const mode = String(
    decision?.execution_mode ||
    decision?.executionMode ||
    decision?.decisionTab?.execution_mode ||
    session?.execution_mode ||
    ''
  ).toLowerCase();
  return mode === 'full_access';
}

/**
 * Extrae nodos de workflow que están esperando aprobación humana o resolución tras un fallo
 * a partir del historial de eventos de la sesión (más reciente primero o cronológico).
 */
export function extractPendingWorkflowActions(events = [], session = {}) {
  if (!Array.isArray(events) || events.length === 0) {
    return { approvals: [], failedNodes: [] };
  }
  // Ordenar cronológicamente por secuencia (o preservar orden invertido si vienen más recientes primero)
  const ordered = [...events].sort((a, b) => (Number(a?.sequence) || 0) - (Number(b?.sequence) || 0));
  const pendingApprovals = new Map();
  const pendingFailed = new Map();
  const defaultExecId = session?.sessionId && session.sessionId !== 'ready' ? `wfx-${session.sessionId}` : null;
  const sessionFullAccess = String(session?.execution_mode || '').toLowerCase() === 'full_access';

  for (const ev of ordered) {
    const type = String(ev?.type || '');
    const p = ev?.payload || {};
    const execId = p.execution_id || defaultExecId;
    const nodeId = p.node_id || ev?.node_id;
    const key = execId && nodeId ? `${execId}::${nodeId}` : null;

    if (type === 'workflow.approval_requested' && key) {
      pendingApprovals.set(key, {
        key,
        executionId: execId,
        nodeId,
        nodeName: p.node_name || nodeId,
        agentName: p.agent_name || '',
        prompt: p.prompt || p.message || p.reason || 'Este nodo requiere confirmación humana para continuar.',
        isFullAccess: sessionFullAccess || String(p.execution_mode || '').toLowerCase() === 'full_access',
        timestamp: ev.timestamp || null,
      });
    } else if (
      (type === 'workflow.approval_resolved' ||
        type === 'workflow.node_approved' ||
        type === 'workflow.node_rejected' ||
        type === 'workflow.node_completed') &&
      key
    ) {
      pendingApprovals.delete(key);
      pendingFailed.delete(key);
    } else if (type === 'workflow.node_failed' && key && p.awaiting_resolution !== false && p.recoverable !== false) {
      pendingFailed.set(key, {
        key,
        executionId: execId,
        nodeId,
        nodeName: p.node_name || nodeId,
        agentName: p.agent_name || '',
        error: p.error || p.reason || p.message || 'El nodo ha fallado y espera tu decisión.',
        isFullAccess: sessionFullAccess || String(p.execution_mode || '').toLowerCase() === 'full_access',
        timestamp: ev.timestamp || null,
      });
    } else if ((type === 'workflow.node_resolved' || type === 'workflow.node_started') && key) {
      pendingFailed.delete(key);
    } else if (type === 'workflow.execution_completed' || type === 'workflow.execution_aborted' || type === 'session.completed') {
      pendingApprovals.clear();
      pendingFailed.clear();
    }
  }

  return {
    approvals: Array.from(pendingApprovals.values()),
    failedNodes: Array.from(pendingFailed.values()),
  };
}

export function wsStatusPresentation(status) {
  switch (status) {
    case 'connected':
      return { label: 'En vivo', color: 'var(--ok)' };
    case 'connecting':
      return { label: 'Conectando…', color: 'var(--accent)' };
    case 'paused':
      return { label: 'Pausado', color: 'var(--bad)' };
    case 'revoked':
      return { label: 'Revocado', color: 'var(--bad)' };
    case 'disconnected':
    case 'error':
    case 'failed':
      return { label: 'Reconectando…', color: 'var(--muted)' };
    default:
      return { label: 'Listo', color: 'var(--muted)' };
  }
}
