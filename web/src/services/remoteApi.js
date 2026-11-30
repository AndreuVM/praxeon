/**
 * Cliente REST para acceso remoto (AR-05 · AR-06 · RM-002 / RM-006 + Web Push móvil).
 *
 * - Emparejamiento QR/manual, cierre de sesión, notificaciones Web Push y parseo de códigos de emparejamiento (móvil PWA).
 * - Gestión de dispositivos, pausa/reanudación y auditoría (panel de escritorio local).
 */

import {
  authFetch,
  clearRemoteOperatorToken,
  setRemoteAuthActive,
  setRemoteOperatorToken,
} from './api';

const REMOTE_BASE = '/v1/remote';

async function parseError(res) {
  let detail = `HTTP ${res.status}`;
  try {
    const json = await res.json();
    if (json && json.detail) {
      detail = typeof json.detail === 'string' ? json.detail : JSON.stringify(json.detail);
    }
  } catch {
    // cuerpo no JSON
  }
  const err = new Error(detail);
  err.status = res.status;
  const retryAfter = res.headers?.get?.('Retry-After');
  if (retryAfter) {
    const parsed = Number(retryAfter);
    if (Number.isFinite(parsed) && parsed > 0) err.retryAfter = parsed;
  }
  return err;
}

/**
 * Interpreta la entrada de emparejamiento proveniente del escáner QR, URL o campo manual.
 * Formatos admitidos:
 *  1) JSON de QR: `{"pair_id":"...","pair_secret":"...","scope":"...","host_id":"..."}`
 *  2) URL con `?pair=<id>.<secret>` o `#pair=<id>.<secret>` o `?pair_id=...&pair_secret=...`
 *  3) Código manual `<pair_id>.<pair_secret>`
 */
export function parsePairingInput(raw) {
  const trimmed = String(raw || '').trim();
  if (!trimmed) return null;

  // 1) JSON de QR
  if (trimmed.startsWith('{') && trimmed.endsWith('}')) {
    try {
      const obj = JSON.parse(trimmed);
      const pairId = String(obj.pair_id || '').trim();
      const pairSecret = String(obj.pair_secret || '').trim();
      if (pairId && pairSecret) {
        return {
          pair_id: pairId,
          pair_secret: pairSecret,
          manual_code: `${pairId}.${pairSecret}`,
          scope: obj.scope ? String(obj.scope) : undefined,
          host_id: obj.host_id ? String(obj.host_id) : undefined,
        };
      }
      if (obj.manual_code) {
        return parsePairingInput(String(obj.manual_code));
      }
    } catch {
      return null;
    }
  }

  // 2) URL con parámetros de emparejamiento
  if (/^https?:\/\//i.test(trimmed)) {
    try {
      const u = new URL(trimmed);
      const qPair = u.searchParams.get('pair');
      if (qPair) return parsePairingInput(qPair);
      const qId = u.searchParams.get('pair_id');
      const qSecret = u.searchParams.get('pair_secret');
      if (qId && qSecret) {
        return {
          pair_id: qId.trim(),
          pair_secret: qSecret.trim(),
          manual_code: `${qId.trim()}.${qSecret.trim()}`,
        };
      }
      if (u.hash) {
        const hashParams = new URLSearchParams(u.hash.replace(/^#/, ''));
        const hPair = hashParams.get('pair');
        if (hPair) return parsePairingInput(hPair);
      }
    } catch {
      return null;
    }
  }

  // 3) Código manual <pair_id>.<pair_secret>
  const dot = trimmed.indexOf('.');
  if (dot > 0 && dot < trimmed.length - 1) {
    const pairId = trimmed.slice(0, dot).trim();
    const pairSecret = trimmed.slice(dot + 1).trim();
    if (pairId && pairSecret && !/\s/.test(pairId) && !/\s/.test(pairSecret)) {
      return {
        pair_id: pairId,
        pair_secret: pairSecret,
        manual_code: `${pairId}.${pairSecret}`,
      };
    }
  }

  return null;
}

/** Canjea un reto QR o código manual en /v1/remote/pair/complete. */
export async function completeRemotePairing({ pairId, pairSecret, manualCode, deviceName }) {
  const payload = {};
  if (pairId && pairSecret) {
    payload.pair_id = pairId;
    payload.pair_secret = pairSecret;
  } else if (manualCode) {
    payload.manual_code = manualCode;
  }
  if (deviceName && String(deviceName).trim()) {
    payload.device_name = String(deviceName).trim().slice(0, 64);
  }

  const res = await authFetch(`${REMOTE_BASE}/pair/complete`, {
    method: 'POST',
    body: JSON.stringify(payload),
    _skipRefresh: true,
  });
  if (!res.ok) throw await parseError(res);

  const json = await res.json();
  const data = json?.data || {};
  setRemoteAuthActive(true);
  if (data.remote_operator_token) {
    setRemoteOperatorToken(data.remote_operator_token);
  }
  return data;
}

/** Cierra sesión del dispositivo móvil, revoca sus tokens y limpia credenciales locales. */
export async function logoutRemoteDevice() {
  try {
    await authFetch(`${REMOTE_BASE}/logout`, {
      method: 'POST',
      body: JSON.stringify({}),
      _skipRefresh: true,
    });
  } finally {
    setRemoteAuthActive(false);
    clearRemoteOperatorToken();
  }
}

// ------------------------------------------------------------------ Web Push móvil

export async function fetchRemotePushStatus() {
  const res = await authFetch(`${REMOTE_BASE}/push/vapid-key`);
  if (!res.ok) throw await parseError(res);
  return (await res.json()).data;
}

export async function subscribeRemotePush({ endpoint, keys, userAgent } = {}) {
  const res = await authFetch(`${REMOTE_BASE}/push/subscribe`, {
    method: 'POST',
    body: JSON.stringify({
      endpoint,
      keys,
      user_agent: userAgent || (typeof navigator !== 'undefined' ? navigator.userAgent : null),
    }),
  });
  if (!res.ok) throw await parseError(res);
  return (await res.json()).data;
}

export async function unsubscribeRemotePush(endpoint = null) {
  const res = await authFetch(`${REMOTE_BASE}/push/unsubscribe`, {
    method: 'POST',
    body: JSON.stringify(endpoint ? { endpoint } : {}),
  });
  if (!res.ok) throw await parseError(res);
  return (await res.json()).data;
}

export async function sendTestRemotePush() {
  const res = await authFetch(`${REMOTE_BASE}/push/test`, { method: 'POST' });
  if (!res.ok) throw await parseError(res);
  return (await res.json()).data;
}

// ------------------------------------------------------------------ Gestión de escritorio (solo local)

export async function fetchRemoteStatus() {
  const res = await authFetch(`${REMOTE_BASE}/status`);
  if (!res.ok) throw await parseError(res);
  return (await res.json()).data;
}

export async function startRemotePairing({ scope = 'ver', deviceName = null, ttlSeconds = 120, confirmTotal = false } = {}) {
  const res = await authFetch(`${REMOTE_BASE}/pair/start`, {
    method: 'POST',
    body: JSON.stringify({
      scope,
      device_name: deviceName || null,
      ttl_seconds: ttlSeconds,
      confirm_total: Boolean(confirmTotal),
    }),
  });
  if (!res.ok) throw await parseError(res);
  return (await res.json()).data;
}

export async function fetchRemoteDevices(includeRevoked = false) {
  const q = includeRevoked ? '?include_revoked=true' : '';
  const res = await authFetch(`${REMOTE_BASE}/devices${q}`);
  if (!res.ok) throw await parseError(res);
  return (await res.json()).data || [];
}

export async function revokeRemoteDevice(deviceId) {
  const res = await authFetch(`${REMOTE_BASE}/devices/${encodeURIComponent(deviceId)}`, {
    method: 'DELETE',
  });
  if (!res.ok) throw await parseError(res);
  return (await res.json()).data;
}

export async function revokeAllRemoteDevices() {
  const res = await authFetch(`${REMOTE_BASE}/devices/revoke-all`, {
    method: 'POST',
  });
  if (!res.ok) throw await parseError(res);
  return (await res.json()).data;
}

export async function pauseRemoteAccess() {
  const res = await authFetch(`${REMOTE_BASE}/pause`, { method: 'POST' });
  if (!res.ok) throw await parseError(res);
  return (await res.json()).data;
}

export async function resumeRemoteAccess() {
  const res = await authFetch(`${REMOTE_BASE}/resume`, { method: 'POST' });
  if (!res.ok) throw await parseError(res);
  return (await res.json()).data;
}

export async function fetchRemoteAudit(limit = 100) {
  const res = await authFetch(`${REMOTE_BASE}/audit?limit=${encodeURIComponent(limit)}`);
  if (!res.ok) throw await parseError(res);
  return (await res.json()).data || [];
}

export async function fetchRemoteAuditSummary(limit = 200) {
  const res = await authFetch(`${REMOTE_BASE}/audit/summary?limit=${encodeURIComponent(limit)}`);
  if (!res.ok) throw await parseError(res);
  return (await res.json()).data;
}

export async function rotateHostIdentity() {
  const res = await authFetch(`${REMOTE_BASE}/host-identity/rotate`, { method: 'POST' });
  if (!res.ok) throw await parseError(res);
  return (await res.json()).data;
}

export async function rotateDeviceOperatorToken(deviceId) {
  const res = await authFetch(`${REMOTE_BASE}/devices/${encodeURIComponent(deviceId)}/rotate-operator-token`, {
    method: 'POST',
  });
  if (!res.ok) throw await parseError(res);
  return (await res.json()).data;
}
