import { useCallback, useEffect, useState } from 'react';
import {
  fetchRemotePushStatus,
  sendTestRemotePush,
  subscribeRemotePush,
  unsubscribeRemotePush,
} from '../../services/remoteApi';
import {
  approvalNotificationTag,
  closeApprovalNotifications,
  describeApprovalEventForNotification,
  getExistingPushSubscription,
  getNotificationPermission,
  isApprovalResolvedEvent,
  isNotificationApiSupported,
  isStandaloneDisplayMode,
  isWebPushSupported,
  parseApprovalNotificationIntent,
  showBackgroundApprovalNotification,
  subscribeWebPush,
  unsubscribeWebPush,
} from '../../utils/mobileNotifications';

const MOBILE_PUSH_DISMISSED_KEY = 'praxeon_mobile_push_dismissed';

function loadPushBannerDismissed() {
  try {
    return typeof window !== 'undefined' && window.localStorage.getItem(MOBILE_PUSH_DISMISSED_KEY) === '1';
  } catch {
    return false;
  }
}

function savePushBannerDismissed(dismissed) {
  try {
    if (typeof window !== 'undefined') {
      if (dismissed) window.localStorage.setItem(MOBILE_PUSH_DISMISSED_KEY, '1');
      else window.localStorage.removeItem(MOBILE_PUSH_DISMISSED_KEY);
    }
  } catch {
    // ignorar cuota
  }
}

export default function useRemotePush({ isRemoteDevice, agent, tabRef, setTab, setDetailSheet, recoverConnection, notify }) {
  const [pushPanelOpen, setPushPanelOpen] = useState(false);
  const [pushBannerDismissed, setPushBannerDismissed] = useState(loadPushBannerDismissed);
  const [pushState, setPushState] = useState({
    supported: false,
    notifApi: false,
    standalone: false,
    permission: 'default',
    serverEnabled: false,
    subscribed: false,
    vapidKey: null,
    busy: false,
    error: '',
  });

  const refreshPushState = useCallback(async ({ autoSync = false } = {}) => {
    const supported = isWebPushSupported();
    const notifApi = isNotificationApiSupported();
    const standalone = isStandaloneDisplayMode();
    const permission = getNotificationPermission();
    if (!isRemoteDevice) {
      setPushState((prev) => ({ ...prev, supported, notifApi, standalone, permission }));
      return;
    }
    try {
      const statusData = await fetchRemotePushStatus();
      const serverEnabled = Boolean(statusData?.enabled && statusData?.public_key);
      const vapidKey = statusData?.public_key || null;
      const existingSub = supported ? await getExistingPushSubscription() : null;
      let subscribed = Boolean(existingSub && statusData?.subscribed);

      if (autoSync && supported && serverEnabled && permission === 'granted' && (!subscribed || existingSub)) {
        try {
          const payload = await subscribeWebPush(vapidKey);
          await subscribeRemotePush(payload);
          subscribed = true;
        } catch {
          // la sincronización silenciosa no debe bloquear la vista
        }
      }

      setPushState((prev) => ({
        ...prev,
        supported,
        notifApi,
        standalone,
        permission,
        serverEnabled,
        vapidKey,
        subscribed,
        error: '',
      }));
    } catch (err) {
      setPushState((prev) => ({
        ...prev,
        supported,
        notifApi,
        standalone,
        permission,
        error: err?.message || '',
      }));
    }
  }, [isRemoteDevice]);

  useEffect(() => {
    refreshPushState({ autoSync: true });
  }, [refreshPushState]);

  // Enlace profundo desde notificación del sistema (?tab=approvals&session=...)
  useEffect(() => {
    if (typeof window === 'undefined') return;
    const intent = parseApprovalNotificationIntent(window.location.search);
    if (!intent.tab && !intent.sessionId) return;
    if (intent.sessionId) {
      agent.loadSession(intent.sessionId);
    }
    if (intent.tab) {
      setTab(intent.tab);
    } else if (intent.sessionId) {
      setTab('approvals');
    }
    try {
      const u = new URL(window.location.href);
      u.searchParams.delete('tab');
      u.searchParams.delete('session');
      const nextSearch = u.searchParams.toString();
      window.history.replaceState({}, '', `${u.pathname}${nextSearch ? `?${nextSearch}` : ''}${u.hash}`);
    } catch {
      // ignorar si history API falla
    }
  }, [agent, setTab]);

  // Mensajes del Service Worker (al recibir push o al pulsar notificación)
  useEffect(() => {
    const sw = typeof navigator !== 'undefined' ? navigator.serviceWorker : null;
    if (!sw?.addEventListener) return undefined;
    const onSwMessage = (event) => {
      const msg = event?.data;
      if (!msg || typeof msg !== 'object') return;
      if (msg.type === 'praxeon:open-approval') {
        if (msg.sessionId && agent.getState().session?.sessionId !== msg.sessionId) {
          agent.loadSession(msg.sessionId);
        } else {
          recoverConnection?.();
        }
        if (msg.nodeId) agent.selectNode(msg.nodeId);
        setDetailSheet(null);
        setTab('approvals');
      } else if (msg.type === 'praxeon:push-received') {
        const pushSid = msg.payload?.data?.sessionId;
        const currentSid = agent.getState().session?.sessionId;
        if (pushSid && (!currentSid || currentSid === 'ready')) {
          agent.loadSession(pushSid);
        } else {
          recoverConnection?.();
        }
        if (typeof document !== 'undefined' && document.visibilityState === 'visible') {
          notify(msg.payload?.body || 'Confirmación humana pendiente en Aprobaciones.', { tone: 'info' });
        }
      }
    };
    sw.addEventListener('message', onSwMessage);
    return () => sw.removeEventListener('message', onSwMessage);
  }, [agent, recoverConnection, setDetailSheet, setTab, notify]);

  const handleRuntimeEvent = useCallback((ev) => {
    if (!ev || typeof ev !== 'object') return;
    const activeSid = agent.getState().session?.sessionId || '';
    if (isApprovalResolvedEvent(ev)) {
      const type = String(ev.type || ev.event_type || '');
      if (type === 'session.completed') {
        closeApprovalNotifications();
      } else {
        const tag = approvalNotificationTag({
          sessionId: ev.session_id || activeSid,
          nodeId: ev.payload?.node_id || ev.node_id,
          decisionId: ev.decision_id,
        });
        closeApprovalNotifications(tag);
      }
      return;
    }
    const notice = describeApprovalEventForNotification(ev, activeSid);
    if (!notice) return;
    if (typeof document !== 'undefined' && document.visibilityState !== 'visible') {
      showBackgroundApprovalNotification(notice);
    } else if (tabRef.current !== 'approvals') {
      notify('Confirmación humana pendiente en Aprobaciones.', { tone: 'info' });
    }
  }, [agent, tabRef, notify]);

  const enablePush = async () => {
    setPushState((prev) => ({ ...prev, busy: true, error: '' }));
    try {
      let key = pushState.vapidKey;
      if (!key) {
        const st = await fetchRemotePushStatus();
        key = st?.public_key || null;
      }
      const subscription = await subscribeWebPush(key);
      await subscribeRemotePush(subscription);
      savePushBannerDismissed(false);
      setPushBannerDismissed(false);
      setPushState((prev) => ({
        ...prev,
        busy: false,
        permission: getNotificationPermission(),
        serverEnabled: true,
        vapidKey: key,
        subscribed: true,
        error: '',
      }));
      notify('Notificaciones del sistema activadas.', { tone: 'info' });
    } catch (err) {
      setPushState((prev) => ({
        ...prev,
        busy: false,
        permission: getNotificationPermission(),
        error: err?.message || 'No se pudieron activar las notificaciones.',
      }));
    }
  };

  const disablePush = async () => {
    setPushState((prev) => ({ ...prev, busy: true, error: '' }));
    try {
      const endpoint = await unsubscribeWebPush().catch(() => null);
      await unsubscribeRemotePush(endpoint).catch(() => {});
      setPushState((prev) => ({ ...prev, busy: false, subscribed: false, error: '' }));
      notify('Notificaciones del sistema desactivadas.', { tone: 'info' });
    } catch (err) {
      setPushState((prev) => ({
        ...prev,
        busy: false,
        error: err?.message || 'No se pudieron desactivar las notificaciones.',
      }));
    }
  };

  const testPush = async () => {
    setPushState((prev) => ({ ...prev, busy: true, error: '' }));
    try {
      const res = await sendTestRemotePush();
      setPushState((prev) => ({ ...prev, busy: false }));
      if ((res?.sent || 0) > 0) {
        notify('Notificación de prueba enviada al sistema.', { tone: 'info' });
      } else {
        const firstErr = res?.results?.[0]?.error || 'El servicio push no aceptó la entrega.';
        setPushState((prev) => ({ ...prev, error: firstErr }));
      }
    } catch (err) {
      setPushState((prev) => ({ ...prev, busy: false, error: err?.message || 'Fallo al enviar prueba push.' }));
    }
  };

  const cleanupPushOnLogout = async () => {
    try {
      const endpoint = await unsubscribeWebPush().catch(() => null);
      if (endpoint) await unsubscribeRemotePush(endpoint).catch(() => {});
    } catch {
      // best-effort al cerrar sesión
    }
  };

  const dismissPromptBanner = () => {
    savePushBannerDismissed(true);
    setPushBannerDismissed(true);
  };

  const showPromptBanner =
    isRemoteDevice &&
    pushState.supported &&
    pushState.serverEnabled &&
    !pushState.subscribed &&
    pushState.permission !== 'denied' &&
    !pushBannerDismissed &&
    !pushPanelOpen;

  return {
    pushState,
    pushPanelOpen,
    setPushPanelOpen,
    showPromptBanner,
    enablePush,
    disablePush,
    testPush,
    cleanupPushOnLogout,
    dismissPromptBanner,
    handleRuntimeEvent,
  };
}
