/**
 * Utilidades de notificaciones del sistema para la PWA móvil de PRAXEON.
 *
 * Soporta:
 * 1. Suscripción Web Push (VAPID) para recibir avisos aunque la app esté cerrada o el móvil bloqueado.
 * 2. Respaldo local mediante ServiceWorkerRegistration.showNotification si la app está en segundo plano.
 * 3. Cierre automático de avisos ya resueltos y enlace profundo a la pestaña de aprobaciones.
 */

export function urlBase64ToUint8Array(base64Url) {
  const clean = String(base64Url || '').trim();
  if (!clean) return new Uint8Array(0);
  const padding = '='.repeat((4 - (clean.length % 4)) % 4);
  const base64 = (clean + padding).replace(/-/g, '+').replace(/_/g, '/');
  const raw = atob(base64);
  const output = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i += 1) {
    output[i] = raw.charCodeAt(i);
  }
  return output;
}

export function uint8ArrayToBase64Url(bytes) {
  if (!bytes || bytes.length === 0) return '';
  let binary = '';
  for (let i = 0; i < bytes.length; i += 1) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

export function extractPushSubscriptionPayload(sub) {
  if (!sub) return null;
  const json = typeof sub.toJSON === 'function' ? sub.toJSON() : sub;
  const endpoint = String(json?.endpoint || sub.endpoint || '').trim();
  let p256dh = String(json?.keys?.p256dh || '').trim();
  let auth = String(json?.keys?.auth || '').trim();
  if ((!p256dh || !auth) && typeof sub.getKey === 'function') {
    const rawP256 = sub.getKey('p256dh');
    const rawAuth = sub.getKey('auth');
    if (rawP256) p256dh = uint8ArrayToBase64Url(new Uint8Array(rawP256));
    if (rawAuth) auth = uint8ArrayToBase64Url(new Uint8Array(rawAuth));
  }
  if (!endpoint || !p256dh || !auth) return null;
  return { endpoint, keys: { p256dh, auth } };
}

export function parseApprovalNotificationIntent(search = '') {
  try {
    const qs = new URLSearchParams(String(search || '').replace(/^\?/, ''));
    const rawTab = String(qs.get('tab') || '').toLowerCase().trim();
    const allowedTabs = new Set(['workspaces', 'sessions', 'chat', 'approvals']);
    const tab = allowedTabs.has(rawTab) ? rawTab : null;
    const rawSid = String(qs.get('session') || '').trim();
    const sessionId = rawSid && rawSid.length <= 128 ? rawSid : null;
    return { tab, sessionId };
  } catch {
    return { tab: null, sessionId: null };
  }
}

export function approvalNotificationTag({ sessionId = '', nodeId = '', decisionId = '' } = {}) {
  const rawSid = String(sessionId || '').trim();
  const sid = rawSid.startsWith('wfx-') ? rawSid.slice(4) : rawSid;
  const target = String(nodeId || decisionId || 'pending').trim();
  return `praxeon-approval-${sid}-${target}`.slice(0, 128);
}

export function describeApprovalEventForNotification(ev, fallbackSessionId = '') {
  if (!ev || typeof ev !== 'object') return null;
  const type = String(ev.type || ev.event_type || '');
  const p = ev.payload && typeof ev.payload === 'object' ? ev.payload : {};
  const rawSid = String(ev.session_id || p.session_id || fallbackSessionId || '').trim();
  const sessionId = rawSid.startsWith('wfx-') ? rawSid.slice(4) : rawSid;
  const nodeId = p.node_id || ev.node_id || null;
  const decisionId = ev.decision_id || p.decision_id || null;

  if (type !== 'approval.requested' && type !== 'workflow.approval_requested' && type !== 'workflow.node_failed') {
    return null;
  }
  if (type === 'workflow.node_failed' && (p.awaiting_resolution === false || p.recoverable === false)) {
    return null;
  }

  let title = 'PRAXEON · Confirmación requerida';
  let body = 'Una sesión espera tu aprobación humana.';
  if (type === 'workflow.approval_requested' || p.source === 'workflow' || p.execution_id) {
    const subject = p.node_name || p.tool || nodeId || 'nodo';
    const detail = p.prompt || p.reason || 'Un nodo del workflow espera tu aprobación.';
    title = 'PRAXEON · Aprobación de workflow';
    body = `${subject}: ${detail}`;
  } else if (type === 'workflow.node_failed') {
    const subject = p.node_name || nodeId || 'nodo';
    title = 'PRAXEON · Nodo fallido';
    body = `${subject} ha fallado y espera tu decisión.`;
  } else {
    const reasons = Array.isArray(p.reasons) ? p.reasons : p.reasons ? [p.reasons] : p.reason_code ? [p.reason_code] : [];
    const detail = reasons[0] ? String(reasons[0]) : 'Una acción necesita confirmación humana.';
    const level = p.risk_level ? ` (riesgo ${p.risk_level})` : '';
    body = `${detail}${level}`;
  }

  if (body.length > 180) {
    body = `${body.slice(0, 177).trimEnd()}...`;
  }

  const tag = approvalNotificationTag({ sessionId, nodeId, decisionId });
  const url = sessionId ? `/?tab=approvals&session=${encodeURIComponent(sessionId)}` : '/?tab=approvals';
  return { title, body, tag, url, sessionId, nodeId, decisionId };
}

export function isApprovalResolvedEvent(ev) {
  const type = String(ev?.type || ev?.event_type || '');
  return (
    type === 'approval.completed' ||
    type === 'workflow.approval_resolved' ||
    type === 'workflow.node_approved' ||
    type === 'workflow.node_rejected' ||
    type === 'workflow.node_resolved' ||
    type === 'session.completed'
  );
}

export function isNotificationApiSupported() {
  return typeof window !== 'undefined' && 'Notification' in window;
}

export function isWebPushSupported() {
  return (
    isNotificationApiSupported() &&
    typeof navigator !== 'undefined' &&
    'serviceWorker' in navigator &&
    'PushManager' in window
  );
}

export function isStandaloneDisplayMode() {
  if (typeof window === 'undefined') return false;
  try {
    return Boolean(window.matchMedia?.('(display-mode: standalone)')?.matches || window.navigator?.standalone === true);
  } catch {
    return false;
  }
}

export function getNotificationPermission() {
  if (!isNotificationApiSupported()) return 'unsupported';
  return window.Notification.permission || 'default';
}

async function getSwRegistration() {
  if (typeof navigator === 'undefined' || !('serviceWorker' in navigator)) return null;
  let reg = await navigator.serviceWorker.getRegistration('/');
  if (!reg) {
    reg = await navigator.serviceWorker.register('/sw.js', { scope: '/' });
  }
  await navigator.serviceWorker.ready;
  return reg;
}

function keysMatch(existingKeyBuffer, vapidPublicKey) {
  if (!existingKeyBuffer || !vapidPublicKey) return false;
  const existingB64 = uint8ArrayToBase64Url(new Uint8Array(existingKeyBuffer));
  return existingB64 === String(vapidPublicKey).trim();
}

export async function getExistingPushSubscription() {
  if (!isWebPushSupported()) return null;
  try {
    const reg = await getSwRegistration();
    return reg?.pushManager ? await reg.pushManager.getSubscription() : null;
  } catch {
    return null;
  }
}

export async function subscribeWebPush(vapidPublicKey) {
  if (!isWebPushSupported()) {
    throw new Error('Este navegador no soporta Web Push en esta vista.');
  }
  if (!vapidPublicKey) {
    throw new Error('El servidor no devolvió clave VAPID pública.');
  }
  let permission = window.Notification.permission;
  if (permission === 'default') {
    permission = await window.Notification.requestPermission();
  }
  if (permission !== 'granted') {
    throw new Error('Permiso de notificaciones denegado en el navegador.');
  }

  const reg = await getSwRegistration();
  if (!reg?.pushManager) {
    throw new Error('Service Worker sin PushManager disponible.');
  }

  let sub = await reg.pushManager.getSubscription();
  if (sub && !keysMatch(sub.options?.applicationServerKey, vapidPublicKey)) {
    await sub.unsubscribe().catch(() => {});
    sub = null;
  }
  if (!sub) {
    sub = await reg.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: urlBase64ToUint8Array(vapidPublicKey),
    });
  }
  const payload = extractPushSubscriptionPayload(sub);
  if (!payload) {
    throw new Error('El navegador devolvió una suscripción Web Push incompleta.');
  }
  return payload;
}

export async function unsubscribeWebPush() {
  const sub = await getExistingPushSubscription();
  if (!sub) return null;
  const endpoint = sub.endpoint || null;
  await sub.unsubscribe();
  return endpoint;
}

export async function showBackgroundApprovalNotification(notice) {
  if (!notice || !isNotificationApiSupported() || window.Notification.permission !== 'granted') return;
  const options = {
    body: notice.body || 'Una sesión espera tu aprobación humana.',
    icon: '/icon-192.png',
    badge: '/icon-192.png',
    tag: notice.tag || 'praxeon-approval',
    renotify: true,
    vibrate: [180, 80, 180],
    data: {
      url: notice.url || '/?tab=approvals',
      sessionId: notice.sessionId || null,
      nodeId: notice.nodeId || null,
      decisionId: notice.decisionId || null,
    },
  };
  options.requireInteraction = true;

  try {
    const reg = await getSwRegistration();
    if (reg && typeof reg.showNotification === 'function') {
      await reg.showNotification(notice.title || 'PRAXEON · Confirmación requerida', options);
      return;
    }
  } catch {
    // respaldo directo con Notification API si SW falla
  }
  try {
    new window.Notification(notice.title || 'PRAXEON · Confirmación requerida', options);
  } catch {
    // algunos navegadores móviles exigen SW para new Notification()
  }
}

export async function closeApprovalNotifications(tag = null) {
  if (typeof navigator === 'undefined' || !('serviceWorker' in navigator)) return;
  try {
    const reg = await navigator.serviceWorker.getRegistration('/');
    if (!reg || typeof reg.getNotifications !== 'function') return;
    const list = await reg.getNotifications(tag ? { tag } : undefined);
    for (const notif of list) {
      if (!tag && notif?.tag && !String(notif.tag).startsWith('praxeon-approval-')) continue;
      notif.close();
    }
  } catch {
    // ignorar si el navegador no soporta getNotifications
  }
}
