import React, { useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  ArrowDown,
  Check,
  Copy,
  Eye,
  EyeOff,
  Paperclip,
  Pause,
  Play,
  ScrollText,
  Send,
  Settings,
  ShieldAlert,
  Square,
} from 'lucide-react';
import Markdown from '../Markdown';
import ModelPicker from '../ModelPicker';
import GeneratedImages from '../GeneratedImages';
import AttachmentTray from '../attachments/AttachmentTray';
import useAttachments from '../attachments/useAttachments';
import useVisionCapability from '../attachments/useVisionCapability';
import { fetchWorkflows } from '../../services/api';
import { presentAnswer } from '../../utils/answerText';
import { deriveChatState } from '../../utils/chatFromEvents';
import { visionNotice } from '../../utils/attachmentRules';
import { PROVIDERS, REASONING_LEVELS, saveChoice, savedChoice } from '../../utils/modelCatalog';

/**
 * Pestaña Chat de la PWA móvil (AR-05 · D7 / D10).
 * - Paridad completa de envío con el escritorio (proveedor, modelo, razonamiento, supervisor, flujo activo, pasos, adjuntos,
 *   sandbox/auto y Full Access con doble confirmación + X-Remote-Operator-Token para alcance `total`).
 * - Siempre envía `workspace_root` explícito del workspace elegido en la PWA sin mutar el escritorio.
 * - Respeta estrictamente `caps` (`ver` = solo lectura, `controlar` = sin Full Access, `total` = paridad completa).
 */
export default function RemoteChatTab({
  session = {},
  chatId = null,
  isRunning = false,
  isPaused = false,
  events = [],
  messages = [],
  onMessagesChange,
  missionConfig = {},
  onConfigChange,
  selectedWorkspace = null,
  nodes = [],
  pendingApprovalsCount = 0,
  caps,
  operatorToken = '',
  onOperatorTokenChange,
  onStartMission,
  onPauseMission,
  onResumeMission,
  onStopMission,
  onSelectStep,
  onOpenEvents,
  onOpenApprovals,
  onPickWorkspace,
}) {
  const [inputText, setInputText] = useState('');
  const [showSettings, setShowSettings] = useState(false);
  const [showOpToken, setShowOpToken] = useState(false);
  const [copiedId, setCopiedId] = useState('');
  const [activeWorkflows, setActiveWorkflows] = useState([]);
  const [showJump, setShowJump] = useState(false);

  const fileInputRef = useRef(null);
  const scrollRef = useRef(null);
  const bottomRef = useRef(null);
  const stickRef = useRef(true);
  const lastEventCountRef = useRef(0);
  const prevSessionIdRef = useRef(session.sessionId);

  const attach = useAttachments(session.sessionId, {
    workspace: selectedWorkspace?.path || null,
    remote: true,
  });

  const llmProvider = missionConfig.llmProvider || 'simulator';
  const customModel = missionConfig.customModel || '';
  const reasoningLevel = missionConfig.reasoningLevel || '';
  const supervisor = missionConfig.supervisor || 'laya';
  const executionMode = missionConfig.executionMode || 'local_restricted';
  const fullAccessConfirmed = Boolean(missionConfig.fullAccessConfirmed);
  const maxSteps = missionConfig.maxSteps ?? 10;
  const workflowId = missionConfig.workflowId || '';

  const updateConfig = (patch) => {
    onConfigChange?.((prev) => ({ ...prev, ...patch }));
  };

  // Si el alcance no permite Full Access, rebajar automáticamente a local_restricted
  useEffect(() => {
    if (!caps.canFullAccess && executionMode === 'full_access') {
      updateConfig({ executionMode: 'local_restricted', fullAccessConfirmed: false });
    }
  }, [caps.canFullAccess, executionMode]); // eslint-disable-line react-hooks/exhaustive-deps

  const loadWorkflows = () => {
    fetchWorkflows()
      .then((res) => {
        const list = (res?.data || []).filter((w) => w.active);
        setActiveWorkflows(list);
      })
      .catch(() => {});
  };

  useEffect(() => {
    loadWorkflows();
  }, []);

  // Sincronizar los mensajes del asistente con los eventos en vivo igual que en escritorio (Conversation.jsx)
  useEffect(() => {
    if (session.sessionId !== prevSessionIdRef.current) {
      prevSessionIdRef.current = session.sessionId;
      lastEventCountRef.current = 0;
    }
    if (!events || events.length === 0) return;
    if (events.length === lastEventCountRef.current && session.status !== 'Completed' && !session.finalAnswer) {
      return;
    }
    lastEventCountRef.current = events.length;

    const derived = deriveChatState([...events].reverse());
    const sessionCompleted =
      derived.completed ||
      String(session.status || '').toLowerCase() === 'completed' ||
      Boolean(session.finalAnswer);

    queueMicrotask(() => {
      onMessagesChange?.((prev) => {
        let lastIdx = -1;
        for (let i = prev.length - 1; i >= 0; i -= 1) {
          if (prev[i].role === 'assistant') {
            lastIdx = i;
            break;
          }
        }
        if (lastIdx === -1) return prev;
        const last = prev[lastIdx];
        const hasLiveProgress =
          last.status === 'running' ||
          isRunning ||
          derived.thoughts.length > (last.thoughts?.length || 0) ||
          (!last.finalAnswer && Boolean(session.finalAnswer || derived.finalAnswer));
        if (!hasLiveProgress) return prev;

        const nextImages =
          Array.isArray(session.generatedImages) && session.generatedImages.length > 0
            ? session.generatedImages
            : last.images;
        const next = {
          ...last,
          thoughts: derived.thoughts.length > 0 ? derived.thoughts : last.thoughts,
          milestones: derived.milestones.length > 0 ? derived.milestones : last.milestones,
          agyActivity: derived.agyActivity.length > 0 ? derived.agyActivity : last.agyActivity,
          activeNode: derived.activeNode || null,
          finalAnswer: session.finalAnswer || derived.finalAnswer || last.finalAnswer,
          images: nextImages,
          status: sessionCompleted || !isRunning ? 'completed' : 'running',
          currentThought: derived.currentThought || last.currentThought,
        };
        const copy = [...prev];
        copy[lastIdx] = next;
        return copy;
      });
    });
  }, [events, isRunning, session.sessionId, session.status, session.finalAnswer, session.generatedImages]); // eslint-disable-line react-hooks/exhaustive-deps

  const updateScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    const gap = el.scrollHeight - el.scrollTop - el.clientHeight;
    stickRef.current = gap < 96;
    setShowJump(gap > 180);
  };

  useEffect(() => {
    if (stickRef.current) {
      bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
    }
  }, [messages.length, events.length]);

  const hasImages = attach.items.some((it) => it.kind === 'image' || it.preview);
  const vision = useVisionCapability(hasImages, llmProvider, customModel, '');
  const vNote = visionNotice(attach.items, vision);

  const isFullAccess = executionMode === 'full_access';
  const fullAccessReady = !isFullAccess || (caps.canFullAccess && fullAccessConfirmed && Boolean(operatorToken.trim()));
  const canSend =
    caps.canControl &&
    !isRunning &&
    Boolean(selectedWorkspace?.path) &&
    Boolean(inputText.trim()) &&
    fullAccessReady &&
    !attach.uploading &&
    !vNote?.blocked;

  const handleSend = (e) => {
    e.preventDefault();
    if (!canSend) return;
    const task = inputText.trim();
    const timeStr = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

    const userMsg = {
      id: `msg-${Date.now()}`,
      role: 'user',
      text: task,
      time: timeStr,
      attachments: attach.ready.length > 0
        ? attach.ready.map(({ name, size }) => ({ id: `${name}-${size}`, name, size, status: 'ready' }))
        : undefined,
      config: {
        llm_provider: llmProvider,
        supervisor,
        execution_mode: executionMode,
      },
    };
    const assistantMsg = {
      id: `assistant-${Date.now() + 1}`,
      role: 'assistant',
      status: 'running',
      time: timeStr,
      currentThought: 'Iniciando misión supervisada desde móvil…',
      thoughts: [],
      agyActivity: [],
      finalAnswer: null,
    };

    const history = messages
      .filter((m) => !m.isWelcome && (m.role === 'user' || (m.role === 'assistant' && (m.finalAnswer || m.thoughts?.length > 0))))
      .map((m) => ({
        role: m.role,
        content: m.role === 'user' ? m.text : (m.finalAnswer || m.thoughts?.[m.thoughts.length - 1]?.thought || ''),
      }))
      .filter((m) => m.content && m.content.trim());

    stickRef.current = true;
    onMessagesChange?.((prev) => [...prev, userMsg, assistantMsg]);
    setInputText('');
    const attachedPaths = attach.ready.map((a) => a.rel_path);
    attach.clear();
    setShowSettings(false);

    onStartMission?.({
      goal: task,
      chat_id: chatId || session?.chatId || undefined,
      execution_mode: executionMode,
      full_access_confirmed: isFullAccess && fullAccessConfirmed,
      autonomous: isFullAccess && fullAccessConfirmed,
      allow_unattended_execution: isFullAccess && fullAccessConfirmed,
      workspace_root: selectedWorkspace.path,
      llm_provider: llmProvider,
      llm_model: customModel.trim() || undefined,
      reasoning_level: reasoningLevel || undefined,
      supervisor,
      max_steps: Number(maxSteps),
      workflow_id: workflowId || undefined,
      chat_history: history.length > 0 ? history : undefined,
      attachments: attachedPaths.length > 0 ? attachedPaths : undefined,
      ...(isFullAccess ? { remote_operator_token: operatorToken.trim() } : {}),
    });
  };

  const resolveNodeId = (th) => {
    if (th.nodeId) return th.nodeId;
    const found = nodes.find((n) => typeof n.label === 'string' && n.label.startsWith(`${th.step}.`));
    return found ? found.id : null;
  };

  const verdictDot = (verdict, live) => {
    const v = String(verdict || '').toUpperCase();
    if (v === 'ALLOW') return 'dot';
    if (v === 'REVIEW') return 'dot review';
    if (v === 'BLOCK' || v === 'BLOCKED') return 'dot bad';
    return live ? 'dot run' : 'dot idle';
  };

  const copyAnswer = (id, text) => {
    navigator.clipboard?.writeText(text);
    setCopiedId(id);
    setTimeout(() => setCopiedId(''), 1800);
  };

  const visibleMessages = messages.filter((m) => !m.isWelcome);

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0, position: 'relative' }}>
      {/* Barra de sesión compacta */}
      <div className="remote-chat-subbar">
        <div style={{ minWidth: 0, flex: 1 }}>
          <div style={{ fontSize: '12px', color: 'var(--text)', fontWeight: 500, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
            {session.sessionId && session.sessionId !== 'ready'
              ? `#${String(session.sessionId).slice(0, 10)} · ${session.goal || 'Sesión activa'}`
              : (selectedWorkspace ? `Nueva conversación en ${selectedWorkspace.alias || selectedWorkspace.name}` : 'Sin workspace seleccionado')}
          </div>
        </div>
        <button
          type="button"
          className="btn btn-secondary"
          style={{ padding: '4px 9px', fontSize: '12px' }}
          onClick={onOpenEvents}
          title="Ver eventos de la sesión"
        >
          <ScrollText size={13} />
          <span>{events.length}</span>
        </button>
      </div>

      {/* Aviso de aprobaciones pendientes en línea */}
      {pendingApprovalsCount > 0 && (
        <button type="button" onClick={onOpenApprovals} className="remote-approval-strip">
          <ShieldAlert size={15} style={{ flexShrink: 0 }} />
          <span style={{ flex: 1, textAlign: 'left' }}>
            {pendingApprovalsCount} {pendingApprovalsCount === 1 ? 'aprobación pendiente' : 'aprobaciones pendientes'}
            {!caps.canControl ? ' (solo lectura)' : ' — tocar para revisar'}
          </span>
        </button>
      )}

      {/* Historial de mensajes */}
      <div ref={scrollRef} onScroll={updateScroll} role="log" aria-live="polite" style={{ flex: 1, minHeight: 0, overflowY: 'auto', padding: '14px 12px 18px' }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '14px', maxWidth: '720px', margin: '0 auto' }}>
          {!selectedWorkspace && visibleMessages.length === 0 && (
            <div className="remote-empty" style={{ gap: '10px', marginTop: '6vh' }}>
              <div>Elige primero un workspace conocido para iniciar o consultar una sesión.</div>
              <button type="button" className="btn btn-primary" onClick={onPickWorkspace}>
                Elegir workspace
              </button>
            </div>
          )}

          {selectedWorkspace && visibleMessages.length === 0 && (
            <div style={{ padding: '24px 6px', color: 'var(--muted)', display: 'flex', flexDirection: 'column', gap: '6px' }}>
              <h3 style={{ fontSize: '17px', fontWeight: 600, color: 'var(--text)' }}>
                {caps.canControl ? 'Dale una misión al agente' : 'Sesión en modo solo lectura'}
              </h3>
              <p style={{ fontSize: 'var(--fs-ui)', lineHeight: 1.55 }}>
                {caps.canControl
                  ? `Workspace activo en móvil: ${selectedWorkspace.alias || selectedWorkspace.name}. Cada paso pasa por el supervisor de PRAXEON.`
                  : 'Abre una sesión existente en la pestaña Sesiones para seguir su razonamiento en vivo.'}
              </p>
            </div>
          )}

          {visibleMessages.map((msg) => {
            if (msg.role === 'user' || msg.role === 'operator') {
              return (
                <div key={msg.id} style={{ alignSelf: 'flex-end', maxWidth: '88%', display: 'flex', flexDirection: 'column', alignItems: 'flex-end', gap: '4px' }}>
                  <div
                    style={{
                      background: 'var(--surface)',
                      border: '1px solid var(--line)',
                      borderRadius: '15px 15px 4px 15px',
                      padding: '9px 13px',
                      fontSize: 'var(--fs-ui)',
                      whiteSpace: 'pre-wrap',
                      overflowWrap: 'anywhere',
                    }}
                  >
                    {msg.text}
                  </div>
                  {msg.attachments?.length > 0 && <AttachmentTray items={msg.attachments} label="Adjuntos" />}
                  <div style={{ fontSize: '11px', color: 'var(--muted)' }}>
                    {msg.role === 'operator' ? 'Operador' : 'Tú'} · {msg.time}
                    {msg.config?.execution_mode === 'full_access' ? ' · Full Access' : ''}
                  </div>
                </div>
              );
            }

            const thoughts = msg.thoughts || [];
            const live = msg.status === 'running' || (isRunning && msg === visibleMessages[visibleMessages.length - 1]);
            const collapsed = Boolean(msg.finalAnswer) && !live && thoughts.length > 0;
            const stepsNodes = thoughts.map((th, idx) => {
              const nodeId = resolveNodeId(th);
              const label = String(th.operation || th.tool || 'acción').replace(/^\s*\d+\.\s*/, '');
              return (
                <button
                  key={`${msg.id}-${th.step}-${idx}`}
                  type="button"
                  onClick={() => onSelectStep?.(nodeId, th)}
                  className="remote-step-btn"
                >
                  <span className={verdictDot(th.verdict, live && idx === thoughts.length - 1)} />
                  <span style={{ flex: 1, minWidth: 0, textAlign: 'left' }}>
                    <span style={{ display: 'block', color: 'var(--text)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {label}
                    </span>
                    {th.reason && (
                      <span style={{ display: 'block', fontSize: '11px', color: 'var(--muted)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                        {th.reason}
                      </span>
                    )}
                  </span>
                  <span style={{ fontSize: '11px', color: 'var(--muted)', flexShrink: 0 }}>Ver ›</span>
                </button>
              );
            });

            return (
              <div key={msg.id} style={{ display: 'flex', flexDirection: 'column', gap: '10px', maxWidth: '100%' }}>
                {!collapsed && stepsNodes}
                {collapsed && (
                  <details className="remote-card" style={{ padding: '8px 11px' }}>
                    <summary style={{ cursor: 'pointer', listStyle: 'none', color: 'var(--muted)', fontSize: 'var(--fs-secondary)', display: 'flex', alignItems: 'center', gap: '8px' }}>
                      <span className="dot idle" />
                      <span>Razonamiento · {thoughts.length} {thoughts.length === 1 ? 'paso' : 'pasos'}</span>
                      <span style={{ marginLeft: 'auto' }}>Ver</span>
                    </summary>
                    <div style={{ display: 'flex', flexDirection: 'column', gap: '8px', marginTop: '10px' }}>
                      {stepsNodes}
                    </div>
                  </details>
                )}

                {live && thoughts.length === 0 && (
                  <div style={{ display: 'flex', alignItems: 'center', gap: '8px', color: 'var(--muted)', fontSize: 'var(--fs-ui)' }}>
                    <span className="pulse-dot" />
                    <span>{msg.currentThought || 'Procesando…'}</span>
                  </div>
                )}

                {msg.activeNode && msg.status !== 'completed' && (
                  <div style={{ display: 'flex', alignItems: 'center', gap: '8px', color: 'var(--muted)', fontSize: 'var(--fs-secondary)' }}>
                    <span className="pulse-dot" />
                    <span>
                      <strong style={{ color: 'var(--text)' }}>{msg.activeNode.agent_name}</strong> · {msg.activeNode.node_name || msg.activeNode.node_id}
                    </span>
                  </div>
                )}

                {msg.images?.length > 0 && <GeneratedImages items={msg.images} />}

                {msg.finalAnswer && (() => {
                  const { text, verdict } = presentAnswer(msg.finalAnswer);
                  return (
                    <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: '10px', fontSize: '11px', color: 'var(--muted)', textTransform: 'uppercase', letterSpacing: '0.06em' }}>
                        <span>Respuesta</span>
                        <button
                          type="button"
                          onClick={() => copyAnswer(msg.id, text)}
                          style={{ background: 'none', border: 0, color: 'var(--muted)', display: 'inline-flex', alignItems: 'center', gap: '4px', fontSize: '12px', textTransform: 'none', letterSpacing: 0 }}
                        >
                          {copiedId === msg.id ? <Check size={12} /> : <Copy size={12} />}
                          <span>{copiedId === msg.id ? 'Copiado' : 'Copiar'}</span>
                        </button>
                      </div>
                      {verdict && (
                        <div style={{ fontSize: 'var(--fs-secondary)', color: verdict === 'approved' ? 'var(--ok)' : 'var(--bad)' }}>
                          {verdict === 'approved' ? 'Veredicto: aprobado' : 'Veredicto: rechazado'}
                        </div>
                      )}
                      <div style={{ fontSize: 'var(--fs-chat)', lineHeight: 1.6 }}>
                        <Markdown text={text} />
                      </div>
                    </div>
                  );
                })()}
              </div>
            );
          })}
          <div ref={bottomRef} />
        </div>
      </div>

      {showJump && (
        <button
          type="button"
          onClick={() => bottomRef.current?.scrollIntoView({ behavior: 'smooth' })}
          aria-label="Ir al final"
          style={{
            position: 'absolute',
            right: '14px',
            bottom: caps.canControl ? '90px' : '58px',
            width: '36px',
            height: '36px',
            borderRadius: '50%',
            background: 'var(--surface)',
            border: '1px solid var(--line)',
            color: 'var(--text)',
            display: 'grid',
            placeItems: 'center',
            zIndex: 4,
          }}
        >
          <ArrowDown size={16} />
        </button>
      )}

      {/* Compositor móvil o aviso solo lectura */}
      {!caps.canControl ? (
        <div className="remote-readonly-footer">
          Modo <strong>Solo lectura</strong> · Empareja este móvil con alcance «Controlar» o «Total» para enviar misiones.
        </div>
      ) : (
        <form onSubmit={handleSend} className="remote-composer">
          {showSettings && (
            <div className="remote-settings-sheet">
              <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '10px' }}>
                <div>
                  <label htmlFor="rm-provider" className="remote-field-label">Proveedor</label>
                  <select
                    id="rm-provider"
                    value={llmProvider}
                    disabled={isRunning}
                    onChange={(e) => updateConfig({ llmProvider: e.target.value, customModel: savedChoice(e.target.value) })}
                    style={{ width: '100%' }}
                  >
                    {PROVIDERS.map((p) => (
                      <option key={p.value} value={p.value}>{p.label}</option>
                    ))}
                  </select>
                </div>
                <div>
                  <label htmlFor="rm-supervisor" className="remote-field-label">Supervisor</label>
                  <select
                    id="rm-supervisor"
                    value={supervisor}
                    disabled={isRunning}
                    onChange={(e) => updateConfig({ supervisor: e.target.value })}
                    style={{ width: '100%' }}
                  >
                    <option value="laya">LAYA</option>
                    <option value="kev">KEV</option>
                    <option value="typesafe">TypeSafe AI</option>
                    <option value="cascade">Cascada</option>
                  </select>
                </div>
              </div>

              <ModelPicker
                provider={llmProvider}
                value={customModel}
                canRefresh={Boolean(caps?.canControl)}
                onChange={(model) => {
                  saveChoice(llmProvider, model);
                  updateConfig({ customModel: model });
                }}
                disabled={isRunning}
              />

              <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '10px' }}>
                <div>
                  <label htmlFor="rm-reasoning" className="remote-field-label">Razonamiento</label>
                  <select
                    id="rm-reasoning"
                    value={reasoningLevel}
                    disabled={isRunning || llmProvider === 'simulator'}
                    onChange={(e) => updateConfig({ reasoningLevel: e.target.value })}
                    style={{ width: '100%' }}
                  >
                    {REASONING_LEVELS.map((opt) => (
                      <option key={opt.value || 'default'} value={opt.value}>{opt.label}</option>
                    ))}
                  </select>
                </div>
                <div>
                  <label htmlFor="rm-workflow" className="remote-field-label">Flujo activo</label>
                  <select
                    id="rm-workflow"
                    value={workflowId}
                    disabled={isRunning}
                    onFocus={loadWorkflows}
                    onChange={(e) => updateConfig({ workflowId: e.target.value })}
                    style={{ width: '100%' }}
                  >
                    <option value="">Sin flujo</option>
                    {activeWorkflows.map((w) => (
                      <option key={w.workflow_id} value={w.workflow_id}>{w.name}</option>
                    ))}
                  </select>
                </div>
              </div>

              <div>
                <label htmlFor="rm-mode" className="remote-field-label">Modo de ejecución</label>
                <select
                  id="rm-mode"
                  value={executionMode}
                  disabled={isRunning}
                  onChange={(e) => {
                    const val = e.target.value;
                    updateConfig({
                      executionMode: val,
                      ...(val !== 'full_access' ? { fullAccessConfirmed: false } : {}),
                    });
                  }}
                  style={{ width: '100%', color: executionMode === 'full_access' ? 'var(--bad)' : undefined }}
                >
                  <option value="auto">Automático (aislado si es posible)</option>
                  <option value="container">Aislado (contenedor)</option>
                  <option value="local_restricted">Local restringido</option>
                  <option value="full_access" disabled={!caps.canFullAccess}>
                    {caps.canFullAccess ? 'Acceso completo (Full Access) ⚠' : 'Acceso completo (requiere alcance total)'}
                  </option>
                </select>
              </div>

              <div>
                <div className="remote-field-label" style={{ display: 'flex', justifyContent: 'space-between' }}>
                  <span>Límite de pasos</span>
                  <span className="mono">{Number(maxSteps) === 0 ? '∞' : maxSteps}</span>
                </div>
                <div style={{ display: 'flex', gap: '6px' }}>
                  {[10, 25, 50, 100, 0].map((preset) => (
                    <button
                      key={preset}
                      type="button"
                      disabled={isRunning}
                      className="btn"
                      onClick={() => updateConfig({ maxSteps: preset })}
                      style={{
                        flex: 1,
                        padding: '6px 0',
                        borderColor: Number(maxSteps) === preset ? 'var(--accent)' : 'var(--line)',
                        color: Number(maxSteps) === preset ? 'var(--text)' : 'var(--muted)',
                      }}
                    >
                      {preset === 0 ? '∞' : preset}
                    </button>
                  ))}
                </div>
              </div>
            </div>
          )}

          {/* Doble confirmación D10 + X-Remote-Operator-Token para Full Access */}
          {isFullAccess && caps.canFullAccess && (
            <div role="alert" style={{ display: 'flex', flexDirection: 'column', gap: '8px', padding: '10px', borderRadius: 'var(--r-card)', border: '1px solid var(--bad)', background: 'rgba(224,122,118,0.08)' }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: '7px', color: 'var(--bad)', fontSize: 'var(--fs-secondary)', fontWeight: 600 }}>
                <AlertTriangle size={14} style={{ flexShrink: 0 }} />
                <span>Acceso completo sin aislamiento · Se notificará inmediatamente al escritorio.</span>
              </div>
              <label style={{ display: 'flex', alignItems: 'center', gap: '8px', fontSize: 'var(--fs-secondary)', color: 'var(--text)', cursor: 'pointer' }}>
                <input
                  type="checkbox"
                  checked={fullAccessConfirmed}
                  onChange={(e) => updateConfig({ fullAccessConfirmed: e.target.checked })}
                  disabled={isRunning}
                />
                <span>Confirmo la ejecución directa sobre el host</span>
              </label>
              <div style={{ display: 'flex', gap: '6px', alignItems: 'center' }}>
                <input
                  type={showOpToken ? 'text' : 'password'}
                  value={operatorToken}
                  onChange={(e) => onOperatorTokenChange?.(e.target.value)}
                  placeholder="Token de operador remoto (rop_…)"
                  autoComplete="off"
                  disabled={isRunning}
                  style={{ flex: 1, fontFamily: 'var(--font-mono)', fontSize: '12px', minHeight: '36px' }}
                />
                <button
                  type="button"
                  className="btn btn-secondary"
                  onClick={() => setShowOpToken((v) => !v)}
                  aria-label={showOpToken ? 'Ocultar token' : 'Mostrar token'}
                  style={{ padding: '6px 9px' }}
                >
                  {showOpToken ? <EyeOff size={14} /> : <Eye size={14} />}
                </button>
              </div>
            </div>
          )}

          <AttachmentTray items={attach.items} onRemove={isRunning ? undefined : attach.remove} />
          {vNote && (
            <div style={{ fontSize: '12px', color: vNote.level === 'error' ? 'var(--bad)' : 'var(--muted)' }}>
              {vNote.message}
            </div>
          )}

          <div style={{ display: 'flex', alignItems: 'flex-end', gap: '8px' }}>
            <button
              type="button"
              className="btn-icon"
              disabled={isRunning || !selectedWorkspace}
              onClick={() => fileInputRef.current?.click()}
              aria-label="Adjuntar archivo"
              style={{ width: '36px', height: '36px', flexShrink: 0 }}
            >
              <Paperclip size={16} />
            </button>
            <input
              ref={fileInputRef}
              type="file"
              multiple
              hidden
              onChange={(e) => {
                attach.addFiles(e.target.files);
                e.target.value = '';
              }}
            />
            <button
              type="button"
              className="btn-icon"
              onClick={() => setShowSettings((v) => !v)}
              aria-expanded={showSettings}
              aria-label="Ajustes de la misión"
              style={{ width: '36px', height: '36px', flexShrink: 0, color: showSettings || isFullAccess ? (isFullAccess ? 'var(--bad)' : 'var(--accent)') : undefined }}
            >
              <Settings size={16} />
            </button>

            <textarea
              rows={1}
              value={inputText}
              disabled={isRunning || !selectedWorkspace}
              onChange={(e) => setInputText(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  if (canSend) handleSend(e);
                }
              }}
              placeholder={
                !selectedWorkspace
                  ? 'Elige un workspace primero…'
                  : isRunning
                    ? 'Misión en curso…'
                    : 'Escribe una misión…'
              }
              style={{
                flex: 1,
                border: 0,
                background: 'transparent',
                resize: 'none',
                outline: 'none',
                fontSize: 'var(--fs-chat)',
                lineHeight: 1.45,
                minHeight: '36px',
                maxHeight: '110px',
                padding: '7px 2px',
              }}
            />

            {!isRunning ? (
              <button type="submit" className="btn btn-primary" disabled={!canSend} style={{ minHeight: '38px', padding: '0 13px', flexShrink: 0 }} aria-label="Enviar misión">
                <Send size={15} />
              </button>
            ) : (
              <div style={{ display: 'flex', gap: '6px', flexShrink: 0 }}>
                {isPaused ? (
                  <button type="button" className="btn btn-secondary" onClick={onResumeMission} aria-label="Reanudar" style={{ minHeight: '38px', padding: '0 10px' }}>
                    <Play size={15} />
                  </button>
                ) : (
                  <button type="button" className="btn btn-secondary" onClick={onPauseMission} aria-label="Pausar" style={{ minHeight: '38px', padding: '0 10px' }}>
                    <Pause size={15} />
                  </button>
                )}
                <button type="button" className="btn btn-danger" onClick={onStopMission} aria-label="Detener" style={{ minHeight: '38px', padding: '0 10px' }}>
                  <Square size={14} />
                </button>
              </div>
            )}
          </div>
        </form>
      )}
    </div>
  );
}
