import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  ArrowLeft,
  CalendarClock,
  FolderOpen,
  History,
  LogOut,
  MessageSquare,
  RefreshCw,
  ShieldAlert,
  WifiOff,
} from 'lucide-react';
import * as api from '../../services/api';
import { logoutRemoteDevice } from '../../services/remoteApi';
import { AgentSession } from '../../state/agentSession';
import useAgentSession from '../../state/useAgentSession';
import { pendingApprovals } from '../../utils/approvals';
import { buildCascadeDecisionModel } from '../../utils/cascadeConfig';
import { rebuildChatFromSession } from '../../utils/chatFromEvents';
import { chatRegistry, loadChatConfig, persistChatConfig } from '../../utils/chatStore';
import { approvalNotificationTag, closeApprovalNotifications } from '../../utils/mobileNotifications';
import {
  extractPendingWorkflowActions,
  isDecisionFullAccess,
  scopeCapabilities,
  wsStatusPresentation,
} from '../../utils/remotePolicy';
import DialogsHost, { notify } from '../Dialogs';
import StepDetail from '../StepDetail';
import EventsPanel from '../EventsPanel';
import RemoteWorkspacesTab from './RemoteWorkspacesTab';
import RemoteSessionsTab from './RemoteSessionsTab';
import RemoteChatTab from './RemoteChatTab';
import RemoteApprovalsTab from './RemoteApprovalsTab';
import RemotePraxisTab from './RemotePraxisTab';
import { RemotePushBell, RemotePushPanel, RemotePushPromptBanner } from './RemotePushControls';
import useRemotePush from './useRemotePush';

const MOBILE_WS_SESSION_KEY = 'praxeon_mobile_workspace';

function loadSavedWorkspacePath() {
  try {
    return typeof window !== 'undefined' ? window.sessionStorage.getItem(MOBILE_WS_SESSION_KEY) || '' : '';
  } catch {
    return '';
  }
}

function saveWorkspacePath(path) {
  try {
    if (typeof window !== 'undefined') {
      if (path) window.sessionStorage.setItem(MOBILE_WS_SESSION_KEY, path);
      else window.sessionStorage.removeItem(MOBILE_WS_SESSION_KEY);
    }
  } catch {
    // ignorar cuota
  }
}

/**
 * PWA móvil instalable de PRAXEON (AR-05 · RM-006 + Web Push móvil).
 * - Un único panel visible a la vez: Workspaces · Sesiones · Chat · Aprobaciones.
 * - Reutiliza `AgentSession` + `useAgentSession` (FE-007) para streaming WS y gap recovery.
 * - Cumple D7 y D10: sin exploración de disco del host, sin mutación del workspace del escritorio,
 *   con paridad completa de misiones (incluido Full Access protegido en alcance `total`).
 */
export default function RemoteApp({ authMe, onLoggedOut, onRevoked }) {
  const isRemoteDevice = authMe?.remote === true;
  const scope = authMe?.remote_scope || (isRemoteDevice ? 'ver' : 'total');
  const caps = useMemo(() => scopeCapabilities(scope), [scope]);
  const deviceName = authMe?.device_name || (isRemoteDevice ? 'Dispositivo móvil' : 'Vista móvil');

  const [tab, setTab] = useState(() => {
    try {
      const raw = new URLSearchParams(window.location.search).get('tab');
      if (['workspaces', 'sessions', 'chat', 'praxis', 'approvals'].includes(raw)) return raw;
    } catch { /* entorno SSR sin window */ }
    return 'workspaces';
  });
  const [workspaces, setWorkspaces] = useState([]);
  const [wsLoading, setWsLoading] = useState(true);
  const [wsError, setWsError] = useState('');
  const [selectedWsPath, setSelectedWsPath] = useState(loadSavedWorkspacePath);
  const [sessionsList, setSessionsList] = useState([]);
  const [sessionsLoading, setSessionsLoading] = useState(false);
  const [wsStatus, setWsStatus] = useState('idle');
  const [pausedBanner, setPausedBanner] = useState(false);
  const [revokedState, setRevokedState] = useState(false);
  const [detailSheet, setDetailSheet] = useState(null); // null | 'step' | 'events'
  const [operatorToken, setOperatorToken] = useState(() => api.getRemoteOperatorToken() || '');

  const tabRef = useRef(tab);
  tabRef.current = tab;
  const sessionsListRef = useRef([]);
  sessionsListRef.current = sessionsList;
  const chatsRef = useRef(null);
  if (!chatsRef.current) chatsRef.current = chatRegistry();
  const onRuntimeEventRef = useRef(null);

  // Instancia única de AgentSession compartida entre pestañas (reutilizando FE-007)
  const agentRef = useRef(null);
  if (!agentRef.current) {
    agentRef.current = new AgentSession(
      {
        api,
        notify,
        chats: chatsRef.current,
        rebuildChat: rebuildChatFromSession,
        buildCascade: buildCascadeDecisionModel,
        getSessionsList: () => sessionsListRef.current,
        setSessionsList,
        ui: {
          showLive: () => setTab('chat'),
          closeDrawer: () => setDetailSheet(null),
          openStep: () => setDetailSheet('step'),
        },
        onRuntimeActive: () => setPausedBanner(false),
        onWsStatus: (status) => {
          setWsStatus(status);
          if (status === 'connected') setPausedBanner(false);
          if (status === 'paused') setPausedBanner(true);
          if (status === 'revoked') setRevokedState(true);
        },
        onEvent: (ev) => onRuntimeEventRef.current?.(ev),
        onConfigChange: (cfg) => persistChatConfig(cfg),
      },
      { config: loadChatConfig() },
    );
  }

  const agent = agentRef.current;
  useEffect(() => {
    agent.activate();
    return () => agent.dispose();
  }, [agent]);

  const {
    chatId,
    session,
    nodes,
    decisionsMap,
    selectedNodeId,
    logs,
    events,
    isRunning,
    isPaused,
    chatMessages,
    missionConfig,
  } = useAgentSession(agent);

  const selectedWorkspace = useMemo(
    () => workspaces.find((w) => w.path === selectedWsPath) || null,
    [workspaces, selectedWsPath],
  );

  const handleOperatorTokenChange = useCallback((val) => {
    setOperatorToken(val);
    api.setRemoteOperatorToken(val);
  }, []);

  const recoverConnection = useCallback(async () => {
    if (revokedState) return;
    const res = await api.fetchMe();
    if (res.ok) {
      setPausedBanner(false);
      // Recuperación de huecos (gap recovery) por REST antes/junto con la reconexión WS
      const st = agent.getState();
      const sid = st.session?.sessionId;
      if (sid && sid !== 'ready') {
        try {
          const missed = await api.fetchEvents(sid, 1, 200, st.maxSeq || 0);
          const list = missed?.data?.events || [];
          for (const ev of list) {
            agent.onMessage({ ['action']: 'event', data: ev });
          }
        } catch {
          // el stream WS completará la sincronización con after_sequence
        }
      }
      agent.stream?.reconnectNow?.();
    } else if (res.status === 503) {
      setPausedBanner(true);
    } else if (res.status === 401) {
      setRevokedState(true);
    }
  }, [agent, revokedState]);

  const {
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
  } = useRemotePush({
    isRemoteDevice,
    agent,
    tabRef,
    setTab,
    setDetailSheet,
    recoverConnection,
    notify,
  });

  onRuntimeEventRef.current = handleRuntimeEvent;

  const loadKnownWorkspaces = useCallback(async () => {
    setWsLoading(true);
    setWsError('');
    try {
      const list = await api.fetchKnownWorkspaces();
      setWorkspaces(list);
      setPausedBanner(false);
      // Si el workspace guardado ya no existe, preseleccionar el activo del escritorio o el primero disponible
      setSelectedWsPath((prev) => {
        if (prev && list.some((w) => w.path === prev && w.exists !== false)) return prev;
        const fallback = list.find((w) => w.is_active && w.exists !== false) || list.find((w) => w.exists !== false);
        const nextPath = fallback ? fallback.path : '';
        saveWorkspacePath(nextPath);
        return nextPath;
      });
    } catch (err) {
      setWsError(err?.message || 'No se pudieron cargar los workspaces conocidos.');
    } finally {
      setWsLoading(false);
    }
  }, []);

  const loadSessionsForWorkspace = useCallback(async (wsPath) => {
    if (!wsPath) {
      setSessionsList([]);
      return;
    }
    setSessionsLoading(true);
    try {
      const res = await api.fetchSessions(wsPath);
      if (res?.data && Array.isArray(res.data)) {
        setSessionsList(res.data);
      }
    } finally {
      setSessionsLoading(false);
    }
  }, []);

  useEffect(() => {
    loadKnownWorkspaces();
  }, [loadKnownWorkspaces]);

  useEffect(() => {
    if (selectedWsPath) {
      loadSessionsForWorkspace(selectedWsPath);
    }
  }, [selectedWsPath, loadSessionsForWorkspace]);

  // Escuchar eventos globales de pausa / revocación, recuperación de red (online) y reactivación desde segundo plano
  useEffect(() => {
    const onPausedEvent = () => setPausedBanner(true);
    const onRevokedEvent = () => setRevokedState(true);
    const onVisibility = () => {
      if (document.visibilityState === 'visible') recoverConnection();
    };
    const onOnline = () => {
      recoverConnection();
    };

    window.addEventListener('praxeon:remote-paused', onPausedEvent);
    window.addEventListener('praxeon:remote-revoked', onRevokedEvent);
    window.addEventListener('online', onOnline);
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      window.removeEventListener('praxeon:remote-paused', onPausedEvent);
      window.removeEventListener('praxeon:remote-revoked', onRevokedEvent);
      window.removeEventListener('online', onOnline);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [recoverConnection]);

  const handleSelectWorkspace = (ws) => {
    setSelectedWsPath(ws.path);
    saveWorkspacePath(ws.path);
    setTab('sessions');
  };

  const handleSelectSession = (sid) => {
    agent.loadSession(sid);
    setTab('chat');
  };

  const handleNewSession = () => {
    agent.newClean();
    setTab('chat');
  };

  const handleLogout = async () => {
    await cleanupPushOnLogout();
    await logoutRemoteDevice();
    saveWorkspacePath('');
    onLoggedOut?.();
  };

  const handleRetryPaused = async () => {
    const res = await api.fetchMe();
    if (res.ok) {
      setPausedBanner(false);
      agent.stream?.reconnectNow?.();
      loadKnownWorkspaces();
      if (selectedWsPath) loadSessionsForWorkspace(selectedWsPath);
    } else if (res.status === 401) {
      setRevokedState(true);
    }
  };

  // Aprobaciones pendientes (decisiones REVIEW + nodos de workflow)
  const pendingDecisions = useMemo(
    () => pendingApprovals({ isRunning, decisionsMap }),
    [isRunning, decisionsMap],
  );

  const workflowActions = useMemo(
    () => extractPendingWorkflowActions(events, session),
    [events, session],
  );

  const totalPendingCount =
    pendingDecisions.length + workflowActions.approvals.length + workflowActions.failedNodes.length;

  const handleApproveDecision = async (item, options) => {
    const ok = await agent.approve(item.decisionId, item.nodeId, options);
    if (ok) {
      closeApprovalNotifications(approvalNotificationTag({ sessionId: session?.sessionId, nodeId: item.nodeId, decisionId: item.decisionId }));
      notify('Decisión aprobada.', { tone: 'info' });
    }
  };

  const handleRejectDecision = async (item, reason) => {
    await agent.reject(item.decisionId, reason, item.nodeId);
    closeApprovalNotifications(approvalNotificationTag({ sessionId: session?.sessionId, nodeId: item.nodeId, decisionId: item.decisionId }));
    notify('Decisión rechazada.', { tone: 'info' });
  };

  const handleApproveWorkflowNode = async (executionId, nodeId, approved, comment, options) => {
    await api.approveExecutionNode(executionId, nodeId, approved, comment, options || {});
    closeApprovalNotifications(approvalNotificationTag({ sessionId: session?.sessionId, nodeId }));
    notify(approved ? 'Nodo de workflow aprobado.' : 'Nodo de workflow rechazado.', { tone: 'info' });
  };

  const handleResolveFailedNode = async (executionId, nodeId, actionName, options) => {
    await api.resolveFailedNode(executionId, nodeId, actionName, options || {});
    closeApprovalNotifications(approvalNotificationTag({ sessionId: session?.sessionId, nodeId }));
    notify(`Resolución enviada: ${actionName}.`, { tone: 'info' });
  };

  const selectedDecision =
    selectedNodeId && selectedNodeId !== 'start'
      ? (decisionsMap[selectedNodeId] || null)
      : null;
  const selectedNode = nodes.find((n) => n.id === selectedNodeId);
  const wsPres = wsStatusPresentation(pausedBanner ? 'paused' : wsStatus);

  // Pantalla de dispositivo revocado
  if (revokedState) {
    return (
      <div className="remote-auth-shell">
        <div className="remote-card" style={{ maxWidth: '420px', width: '100%', gap: '14px', textAlign: 'center' }}>
          <ShieldAlert size={28} style={{ color: 'var(--bad)', margin: '0 auto' }} />
          <h1 style={{ fontSize: '18px', fontWeight: 600 }}>Dispositivo revocado</h1>
          <p style={{ color: 'var(--muted)', fontSize: 'var(--fs-ui)', lineHeight: 1.5 }}>
            El acceso de <strong>{deviceName}</strong> fue revocado desde el escritorio de PRAXEON o su sesión caducó.
          </p>
          <button
            type="button"
            className="btn btn-primary"
            style={{ width: '100%', minHeight: '44px' }}
            onClick={() => {
              api.setRemoteAuthActive(false);
              api.clearRemoteOperatorToken();
              onRevoked?.();
            }}
          >
            Volver a emparejar
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="remote-shell">
      {/* Cabecera móvil */}
      <header className="remote-topbar">
        <div style={{ display: 'flex', alignItems: 'center', gap: '8px', minWidth: 0, flex: 1 }}>
          <span style={{ fontWeight: 600, letterSpacing: '0.04em', fontSize: '13px', flexShrink: 0 }}>PRAXEON</span>
          <span className="remote-pill" style={{ borderColor: caps.tone, color: caps.tone }}>
            {caps.shortLabel}
          </span>
          <span
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: '5px',
              fontSize: '11px',
              color: wsPres.color,
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
            }}
            title={deviceName}
          >
            <span style={{ width: '6px', height: '6px', borderRadius: '50%', background: wsPres.color, flexShrink: 0 }} />
            <span>{wsPres.label}</span>
          </span>
        </div>

        <RemotePushBell
          isRemoteDevice={isRemoteDevice}
          pushState={pushState}
          onToggle={() => setPushPanelOpen((v) => !v)}
        />

        <button
          type="button"
          className="btn-icon"
          onClick={handleLogout}
          title={`Cerrar sesión de ${deviceName}`}
          aria-label="Cerrar sesión remota"
        >
          <LogOut size={16} />
        </button>
      </header>

      {/* Aviso no destructivo si el escritorio pulsó «Pausar acceso remoto» */}
      {pausedBanner && (
        <div role="status" className="remote-paused-banner">
          <WifiOff size={15} style={{ flexShrink: 0 }} />
          <span style={{ flex: 1 }}>Acceso remoto pausado desde el escritorio.</span>
          <button type="button" className="btn btn-secondary" style={{ padding: '4px 10px', fontSize: '12px' }} onClick={handleRetryPaused}>
            <RefreshCw size={12} /> Reintentar
          </button>
        </div>
      )}

      <RemotePushPromptBanner
        visible={showPromptBanner}
        busy={pushState.busy}
        onEnable={enablePush}
        onDismiss={dismissPromptBanner}
      />

      <RemotePushPanel
        open={pushPanelOpen}
        isRemoteDevice={isRemoteDevice}
        pushState={pushState}
        onClose={() => setPushPanelOpen(false)}
        onEnable={enablePush}
        onDisable={disablePush}
        onTest={testPush}
      />

      {/* Un único panel activo a la vez */}
      <main className="remote-main">
        {tab === 'workspaces' && (
          <RemoteWorkspacesTab
            workspaces={workspaces}
            selectedPath={selectedWsPath}
            loading={wsLoading}
            error={wsError}
            onSelect={handleSelectWorkspace}
            onRefresh={loadKnownWorkspaces}
          />
        )}

        {tab === 'sessions' && (
          <RemoteSessionsTab
            workspace={selectedWorkspace}
            sessions={sessionsList}
            currentSessionId={session.sessionId}
            canControl={caps.canControl}
            loading={sessionsLoading}
            onSelectSession={handleSelectSession}
            onNewSession={handleNewSession}
            onRefresh={() => loadSessionsForWorkspace(selectedWsPath)}
            onPickWorkspace={() => setTab('workspaces')}
          />
        )}

        {tab === 'chat' && (
          <RemoteChatTab
            session={session}
            chatId={chatId || agent.chatId}
            isRunning={isRunning}
            isPaused={isPaused}
            events={events}
            messages={chatMessages}
            onMessagesChange={agent.updateChat}
            missionConfig={missionConfig}
            onConfigChange={agent.setMissionConfig}
            selectedWorkspace={selectedWorkspace}
            nodes={nodes}
            pendingApprovalsCount={totalPendingCount}
            caps={caps}
            operatorToken={operatorToken}
            onOperatorTokenChange={handleOperatorTokenChange}
            onStartMission={(cfg) => agent.startMission(cfg)}
            onPauseMission={() => agent.pause()}
            onResumeMission={() => agent.resume()}
            onStopMission={() => agent.stop()}
            onSelectStep={(nodeId) => {
              if (nodeId) agent.selectNode(nodeId);
              setDetailSheet('step');
            }}
            onOpenEvents={() => setDetailSheet('events')}
            onOpenApprovals={() => setTab('approvals')}
            onPickWorkspace={() => setTab('workspaces')}
          />
        )}

        {tab === 'praxis' && (
          <RemotePraxisTab
            selectedWorkspace={selectedWorkspace}
            caps={caps}
            operatorToken={operatorToken}
            onSelectSession={(sid) => handleSelectSession({ session_id: sid })}
          />
        )}

        {tab === 'approvals' && (
          <RemoteApprovalsTab
            pendingDecisions={pendingDecisions}
            workflowActions={workflowActions}
            decisionsMap={decisionsMap}
            session={session}
            caps={caps}
            operatorToken={operatorToken}
            onOperatorTokenChange={handleOperatorTokenChange}
            onApproveDecision={handleApproveDecision}
            onRejectDecision={handleRejectDecision}
            onViewDecision={(item) => {
              if (item?.nodeId) agent.selectNode(item.nodeId);
              setDetailSheet('step');
            }}
            onApproveWorkflowNode={handleApproveWorkflowNode}
            onResolveFailedNode={handleResolveFailedNode}
          />
        )}
      </main>

      {/* Navegación inferior con 5 pestañas */}
      <nav className="remote-tabbar" aria-label="Navegación móvil de PRAXEON">
        <button type="button" className={`remote-tab-btn ${tab === 'workspaces' ? 'is-active' : ''}`} onClick={() => setTab('workspaces')}>
          <FolderOpen size={18} />
          <span>Workspaces</span>
        </button>
        <button type="button" className={`remote-tab-btn ${tab === 'sessions' ? 'is-active' : ''}`} onClick={() => setTab('sessions')}>
          <History size={18} />
          <span>Sesiones</span>
        </button>
        <button type="button" className={`remote-tab-btn ${tab === 'chat' ? 'is-active' : ''}`} onClick={() => setTab('chat')}>
          <MessageSquare size={18} />
          <span>Chat</span>
        </button>
        <button type="button" className={`remote-tab-btn ${tab === 'praxis' ? 'is-active' : ''}`} onClick={() => setTab('praxis')}>
          <CalendarClock size={18} />
          <span>Praxis</span>
        </button>
        <button type="button" className={`remote-tab-btn ${tab === 'approvals' ? 'is-active' : ''}`} onClick={() => setTab('approvals')}>
          <span style={{ position: 'relative', display: 'inline-flex' }}>
            <ShieldAlert size={18} />
            {totalPendingCount > 0 && <span className="remote-tab-badge">{totalPendingCount}</span>}
          </span>
          <span>Aprobaciones</span>
        </button>
      </nav>

      {/* Hoja modal de detalle de paso o eventos */}
      {detailSheet && (
        <div className="remote-sheet" role="dialog" aria-modal="true" aria-label={detailSheet === 'step' ? 'Detalle de la decisión' : 'Eventos de la sesión'}>
          <div className="remote-topbar">
            <button type="button" className="btn btn-secondary" style={{ padding: '5px 10px' }} onClick={() => setDetailSheet(null)}>
              <ArrowLeft size={15} />
              <span>Volver</span>
            </button>
            <span style={{ fontWeight: 600, fontSize: 'var(--fs-ui)' }}>
              {detailSheet === 'step' ? 'Detalle de la decisión' : 'Eventos de la sesión'}
            </span>
            <span style={{ width: '64px' }} />
          </div>
          <div style={{ flex: 1, overflowY: 'auto', padding: '16px 14px 28px' }}>
            {detailSheet === 'step' ? (
              <StepDetail
                decision={selectedDecision}
                nodeId={selectedNodeId}
                title={selectedNode && selectedNodeId !== 'start' ? selectedNode.label : ''}
                session={session}
                readOnly={!caps.canControl}
                onApprove={(decId, nId, extraOptions = null) => {
                  const full = isDecisionFullAccess(selectedDecision, session);
                  if (full && !caps.canFullAccess) {
                    notify('Aprobar acciones Full Access requiere alcance «total».');
                    return;
                  }
                  if (full && !operatorToken.trim()) {
                    notify('Introduce tu X-Remote-Operator-Token en la pestaña Aprobaciones.');
                    setDetailSheet(null);
                    setTab('approvals');
                    return;
                  }
                  const opts = {
                    ...(extraOptions || {}),
                    ...(full ? { includeRemoteOperatorToken: true, remoteOperatorToken: operatorToken.trim() } : {}),
                  };
                  agent.approve(decId, nId, Object.keys(opts).length > 0 ? opts : null);
                }}
                onReject={(decId, reason, nId) => agent.reject(decId, reason, nId)}
                onExecute={(decId, cap) => {
                  const full = isDecisionFullAccess(selectedDecision, session);
                  agent.execute(decId, cap, full ? { includeRemoteOperatorToken: true, remoteOperatorToken: operatorToken.trim() } : null);
                }}
              />
            ) : (
              <EventsPanel logs={logs} events={events} runtime={session.runtime} />
            )}
          </div>
        </div>
      )}

      <DialogsHost />
    </div>
  );
}
