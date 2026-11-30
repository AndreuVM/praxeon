import React, { useState } from 'react';
import { AlertTriangle, Check, Eye, EyeOff, ShieldAlert, ShieldCheck, X } from 'lucide-react';
import { isDecisionFullAccess } from '../../utils/remotePolicy';

/**
 * Pestaña Aprobaciones de la PWA móvil (AR-05 · D7 / D10).
 * Reúne decisiones pendientes (REVIEW) y nodos de workflow en espera o fallidos.
 * Exige `X-Remote-Operator-Token` explícito al aprobar cualquier operación Full Access (alcance `total`).
 */
export default function RemoteApprovalsTab({
  pendingDecisions = [],
  workflowActions = { approvals: [], failedNodes: [] },
  decisionsMap = {},
  session = {},
  caps,
  operatorToken = '',
  onOperatorTokenChange,
  onApproveDecision,
  onRejectDecision,
  onViewDecision,
  onApproveWorkflowNode,
  onResolveFailedNode,
}) {
  const [rejectingId, setRejectingId] = useState(null);
  const [rejectReason, setRejectReason] = useState('');
  const [wfComment, setWfComment] = useState({});
  const [showToken, setShowToken] = useState(false);
  const [busyKey, setBusyKey] = useState('');
  const [localError, setLocalError] = useState('');

  const wfApprovals = workflowActions?.approvals || [];
  const wfFailed = workflowActions?.failedNodes || [];
  const totalCount = pendingDecisions.length + wfApprovals.length + wfFailed.length;

  const hasAnyFullAccess =
    pendingDecisions.some((item) => isDecisionFullAccess(decisionsMap[item.nodeId] || item, session)) ||
    wfApprovals.some((w) => w.isFullAccess) ||
    wfFailed.some((w) => w.isFullAccess);

  const runAction = async (key, fn) => {
    setBusyKey(key);
    setLocalError('');
    try {
      await fn();
    } catch (err) {
      setLocalError(err?.message || 'No se pudo completar la acción.');
    } finally {
      setBusyKey('');
    }
  };

  return (
    <div className="remote-tab-page">
      <div className="remote-section-head">
        <div>
          <h2 style={{ fontSize: '16px', fontWeight: 600 }}>Aprobaciones pendientes</h2>
          <p style={{ fontSize: 'var(--fs-secondary)', color: 'var(--muted)' }}>
            {totalCount === 0
              ? 'No hay acciones esperando confirmación en esta sesión.'
              : `${totalCount} ${totalCount === 1 ? 'solicitud pendiente' : 'solicitudes pendientes'} de tu decisión.`}
          </p>
        </div>
      </div>

      {!caps.canControl && (
        <div className="remote-info-banner">
          Este dispositivo tiene alcance <strong>Solo lectura</strong>: puedes revisar el detalle, pero no aprobar ni rechazar acciones.
        </div>
      )}

      {localError && (
        <div role="alert" className="remote-alert-bad">
          <AlertTriangle size={15} style={{ flexShrink: 0 }} />
          <span>{localError}</span>
        </div>
      )}

      {caps.canFullAccess && hasAnyFullAccess && (
        <div className="remote-card" style={{ borderColor: 'var(--bad)', gap: '8px' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: '8px', color: 'var(--bad)', fontWeight: 600, fontSize: 'var(--fs-secondary)' }}>
            <ShieldAlert size={15} />
            <span>Token de operador requerido para aprobar acciones Full Access</span>
          </div>
          <div style={{ display: 'flex', gap: '8px', alignItems: 'center' }}>
            <input
              type={showToken ? 'text' : 'password'}
              value={operatorToken}
              onChange={(e) => onOperatorTokenChange?.(e.target.value)}
              placeholder="rop_… (X-Remote-Operator-Token)"
              autoComplete="off"
              style={{ flex: 1, fontFamily: 'var(--font-mono)', fontSize: '12px', minHeight: '40px' }}
            />
            <button
              type="button"
              className="btn btn-secondary"
              onClick={() => setShowToken((v) => !v)}
              aria-label={showToken ? 'Ocultar token' : 'Mostrar token'}
              style={{ minHeight: '40px' }}
            >
              {showToken ? <EyeOff size={15} /> : <Eye size={15} />}
            </button>
          </div>
        </div>
      )}

      {totalCount === 0 ? (
        <div className="remote-empty" style={{ gap: '10px' }}>
          <ShieldCheck size={24} style={{ color: 'var(--ok)' }} />
          <div>Todo supervisado. Las aprobaciones de decisiones y nodos de workflow aparecerán aquí al instante.</div>
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
          {pendingDecisions.map((item) => {
            const full = isDecisionFullAccess(decisionsMap[item.nodeId] || item, session);
            const allowedToApprove = caps.canControl && (!full || caps.canFullAccess);
            const missingOpToken = full && caps.canFullAccess && !operatorToken.trim();
            const isRejecting = rejectingId === item.decisionId;
            const busy = busyKey === item.decisionId;
            const suggestion = item.ruleSuggestion || decisionsMap[item.nodeId]?.approvalRuleSuggestion || null;
            const canRemember =
              allowedToApprove &&
              String(item.riskLevel || '').toUpperCase() !== 'CRITICAL' &&
              (!suggestion || suggestion.eligible !== false);
            const buildApproveOpts = (rememberScope) => {
              const opts = {};
              if (rememberScope && rememberScope !== 'once') opts.rememberScope = rememberScope;
              if (full) {
                opts.includeRemoteOperatorToken = true;
                opts.remoteOperatorToken = operatorToken.trim();
              }
              return Object.keys(opts).length > 0 ? opts : null;
            };

            return (
              <div key={item.decisionId} className="remote-card" style={{ borderColor: full ? 'var(--bad)' : 'var(--line)', gap: '10px' }}>
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '8px', flexWrap: 'wrap' }}>
                  <span style={{ fontWeight: 600, fontSize: 'var(--fs-ui)' }}>Decisión en revisión</span>
                  <div style={{ display: 'flex', gap: '6px', flexWrap: 'wrap' }}>
                    {full && (
                      <span className="remote-pill" style={{ borderColor: 'var(--bad)', color: 'var(--bad)' }}>
                        Full Access
                      </span>
                    )}
                    {item.riskLevel && (
                      <span className="remote-pill">Riesgo {String(item.riskLevel).toLowerCase()}</span>
                    )}
                    {item.laya !== undefined && item.laya !== null && (
                      <span className="remote-pill">LAYA {item.laya}</span>
                    )}
                  </div>
                </div>

                <div
                  style={{
                    background: 'var(--bg)',
                    border: '1px solid var(--line)',
                    borderRadius: 'var(--r-ui)',
                    padding: '9px 11px',
                    fontFamily: 'var(--font-mono)',
                    fontSize: '12px',
                    overflowWrap: 'anywhere',
                    whiteSpace: 'pre-wrap',
                  }}
                >
                  {item.tool ? `${item.tool} ` : ''}{item.command || '(acción)'}
                </div>

                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '8px', flexWrap: 'wrap' }}>
                  <button
                    type="button"
                    onClick={() => onViewDecision?.(item)}
                    style={{ background: 'none', border: 0, padding: 0, color: 'var(--accent)', fontSize: 'var(--fs-secondary)', textDecoration: 'underline' }}
                  >
                    Ver detalle completo
                  </button>
                  {full && !caps.canFullAccess && caps.canControl && (
                    <span style={{ fontSize: 'var(--fs-secondary)', color: 'var(--bad)' }}>
                      Aprobar Full Access requiere alcance «total».
                    </span>
                  )}
                </div>

                {caps.canControl && !isRejecting && (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
                    <div style={{ display: 'flex', gap: '8px' }}>
                      <button
                        type="button"
                        className="btn btn-secondary"
                        style={{ flex: 1, minHeight: '42px' }}
                        disabled={busy}
                        onClick={() => { setRejectingId(item.decisionId); setRejectReason(''); }}
                      >
                        <X size={14} /> Rechazar
                      </button>
                      <button
                        type="button"
                        className="btn btn-primary"
                        style={{ flex: 1, minHeight: '42px' }}
                        disabled={busy || !allowedToApprove || missingOpToken}
                        title={missingOpToken ? 'Introduce tu X-Remote-Operator-Token arriba' : undefined}
                        onClick={() =>
                          runAction(item.decisionId, () =>
                            onApproveDecision?.(item, buildApproveOpts('once'))
                          )
                        }
                      >
                        <Check size={14} /> Aprobar
                      </button>
                    </div>
                    {canRemember && (
                      <div style={{ display: 'flex', flexDirection: 'column', gap: '6px', paddingTop: '6px', borderTop: '1px solid var(--line)' }}>
                        <span style={{ fontSize: 'var(--fs-label)', color: 'var(--muted)', overflowWrap: 'anywhere' }}>
                          Aprobar y no volver a preguntar{suggestion?.label ? ` (${suggestion.label})` : ''}:
                        </span>
                        <div style={{ display: 'flex', gap: '8px' }}>
                          <button
                            type="button"
                            className="btn btn-secondary"
                            style={{ flex: 1, minHeight: '38px', fontSize: 'var(--fs-secondary)' }}
                            disabled={busy || missingOpToken}
                            onClick={() =>
                              runAction(item.decisionId, () =>
                                onApproveDecision?.(item, buildApproveOpts('chat'))
                              )
                            }
                          >
                            En este chat
                          </button>
                          <button
                            type="button"
                            className="btn btn-secondary"
                            style={{ flex: 1, minHeight: '38px', fontSize: 'var(--fs-secondary)' }}
                            disabled={busy || missingOpToken}
                            onClick={() =>
                              runAction(item.decisionId, () =>
                                onApproveDecision?.(item, buildApproveOpts('workspace'))
                              )
                            }
                          >
                            En este workspace
                          </button>
                        </div>
                      </div>
                    )}
                  </div>
                )}

                {caps.canControl && isRejecting && (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
                    <input
                      type="text"
                      value={rejectReason}
                      onChange={(e) => setRejectReason(e.target.value)}
                      placeholder="Motivo del rechazo (obligatorio)"
                      style={{ width: '100%', minHeight: '40px' }}
                    />
                    <div style={{ display: 'flex', gap: '8px' }}>
                      <button type="button" className="btn btn-secondary" style={{ flex: 1 }} onClick={() => setRejectingId(null)}>
                        Cancelar
                      </button>
                      <button
                        type="button"
                        className="btn btn-danger"
                        style={{ flex: 1 }}
                        disabled={busy || !rejectReason.trim()}
                        onClick={() =>
                          runAction(item.decisionId, async () => {
                            await onRejectDecision?.(item, rejectReason.trim());
                            setRejectingId(null);
                            setRejectReason('');
                          })
                        }
                      >
                        Confirmar rechazo
                      </button>
                    </div>
                  </div>
                )}
              </div>
            );
          })}

          {wfApprovals.map((wf) => {
            const allowedToApprove = caps.canControl && (!wf.isFullAccess || caps.canFullAccess);
            const missingOpToken = wf.isFullAccess && caps.canFullAccess && !operatorToken.trim();
            const busy = busyKey === wf.key;
            return (
              <div key={wf.key} className="remote-card" style={{ borderColor: wf.isFullAccess ? 'var(--bad)' : 'var(--accent)', gap: '10px' }}>
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '8px' }}>
                  <span style={{ fontWeight: 600 }}>Nodo de flujo: {wf.nodeName}</span>
                  {wf.isFullAccess && <span className="remote-pill" style={{ borderColor: 'var(--bad)', color: 'var(--bad)' }}>Full Access</span>}
                </div>
                <p style={{ fontSize: 'var(--fs-secondary)', color: 'var(--muted)', lineHeight: 1.45 }}>
                  {wf.agentName ? `${wf.agentName} · ` : ''}{wf.prompt}
                </p>
                {caps.canControl && (
                  <>
                    <input
                      type="text"
                      value={wfComment[wf.key] || ''}
                      onChange={(e) => setWfComment((prev) => ({ ...prev, [wf.key]: e.target.value }))}
                      placeholder="Comentario opcional"
                      style={{ width: '100%', minHeight: '38px' }}
                    />
                    <div style={{ display: 'flex', gap: '8px' }}>
                      <button
                        type="button"
                        className="btn btn-secondary"
                        style={{ flex: 1, minHeight: '42px' }}
                        disabled={busy}
                        onClick={() =>
                          runAction(wf.key, () =>
                            onApproveWorkflowNode?.(wf.executionId, wf.nodeId, false, wfComment[wf.key] || '', null)
                          )
                        }
                      >
                        Rechazar
                      </button>
                      <button
                        type="button"
                        className="btn btn-primary"
                        style={{ flex: 1, minHeight: '42px' }}
                        disabled={busy || !allowedToApprove || missingOpToken}
                        onClick={() =>
                          runAction(wf.key, () =>
                            onApproveWorkflowNode?.(
                              wf.executionId,
                              wf.nodeId,
                              true,
                              wfComment[wf.key] || '',
                              wf.isFullAccess ? { includeRemoteOperatorToken: true, remoteOperatorToken: operatorToken.trim() } : null,
                            )
                          )
                        }
                      >
                        Aprobar nodo
                      </button>
                    </div>
                  </>
                )}
              </div>
            );
          })}

          {wfFailed.map((fn) => {
            const allowedToContinue = caps.canControl && (!fn.isFullAccess || caps.canFullAccess);
            const missingOpToken = fn.isFullAccess && caps.canFullAccess && !operatorToken.trim();
            const busy = busyKey === fn.key;
            const opOpts = fn.isFullAccess ? { includeRemoteOperatorToken: true, remoteOperatorToken: operatorToken.trim() } : null;
            return (
              <div key={fn.key} className="remote-card" style={{ borderColor: 'var(--bad)', gap: '10px' }}>
                <div style={{ fontWeight: 600, color: 'var(--bad)' }}>Nodo fallido: {fn.nodeName}</div>
                <p style={{ fontSize: 'var(--fs-secondary)', color: 'var(--muted)', lineHeight: 1.45 }}>{fn.error}</p>
                {caps.canControl && (
                  <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap' }}>
                    <button
                      type="button"
                      className="btn btn-primary"
                      style={{ flex: 1, minHeight: '40px' }}
                      disabled={busy || !allowedToContinue || missingOpToken}
                      onClick={() => runAction(fn.key, () => onResolveFailedNode?.(fn.executionId, fn.nodeId, 'retry', opOpts))}
                    >
                      Reintentar
                    </button>
                    <button
                      type="button"
                      className="btn btn-secondary"
                      style={{ flex: 1, minHeight: '40px' }}
                      disabled={busy || !allowedToContinue || missingOpToken}
                      onClick={() => runAction(fn.key, () => onResolveFailedNode?.(fn.executionId, fn.nodeId, 'skip', opOpts))}
                    >
                      Omitir
                    </button>
                    <button
                      type="button"
                      className="btn btn-danger"
                      style={{ flex: 1, minHeight: '40px' }}
                      disabled={busy}
                      onClick={() => runAction(fn.key, () => onResolveFailedNode?.(fn.executionId, fn.nodeId, 'abort', null))}
                    >
                      Abortar
                    </button>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
