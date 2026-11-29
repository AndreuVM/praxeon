import React from 'react';
import { Plus, RefreshCw, ShieldAlert, ChevronRight, FolderOpen } from 'lucide-react';

function statusBadge(status) {
  const s = String(status || 'Active').toLowerCase();
  if (s === 'active' || s === 'running' || s === 'starting') return { label: 'Activa', color: 'var(--ok)' };
  if (s === 'paused') return { label: 'Pausada', color: 'var(--accent)' };
  if (s === 'completed' || s === 'done') return { label: 'Completada', color: 'var(--muted)' };
  if (s === 'failed' || s === 'error' || s === 'degraded') return { label: 'Con incidencia', color: 'var(--bad)' };
  return { label: status || 'Sesión', color: 'var(--muted)' };
}

function formatWhen(raw) {
  if (!raw) return '';
  try {
    const d = new Date(raw);
    if (Number.isNaN(d.getTime())) return '';
    return d.toLocaleString([], { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit' });
  } catch {
    return '';
  }
}

/**
 * Pestaña Sesiones de la PWA móvil (AR-05 · D7).
 * Lista las sesiones activas y recientes del workspace seleccionado; sin borrado ni purgado desde móvil.
 */
export default function RemoteSessionsTab({
  workspace = null,
  sessions = [],
  currentSessionId = null,
  canControl = false,
  loading = false,
  onSelectSession,
  onNewSession,
  onRefresh,
  onPickWorkspace,
}) {
  if (!workspace) {
    return (
      <div className="remote-tab-page">
        <div className="remote-empty" style={{ gap: '12px' }}>
          <FolderOpen size={22} style={{ color: 'var(--muted)' }} />
          <div>Selecciona primero un workspace conocido para ver sus sesiones.</div>
          <button type="button" className="btn btn-primary" onClick={onPickWorkspace}>
            Elegir workspace
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="remote-tab-page">
      <div className="remote-section-head">
        <div style={{ minWidth: 0 }}>
          <h2 style={{ fontSize: '16px', fontWeight: 600, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
            {workspace.alias || workspace.name}
          </h2>
          <p style={{ fontSize: 'var(--fs-secondary)', color: 'var(--muted)' }}>
            {sessions.length} {sessions.length === 1 ? 'sesión' : 'sesiones'} en este workspace
          </p>
        </div>
        <div style={{ display: 'flex', gap: '8px', flexShrink: 0 }}>
          <button type="button" className="btn btn-secondary" onClick={onRefresh} disabled={loading} aria-label="Actualizar sesiones">
            <RefreshCw size={14} />
          </button>
          {canControl && (
            <button type="button" className="btn btn-primary" onClick={onNewSession}>
              <Plus size={14} />
              <span>Nueva</span>
            </button>
          )}
        </div>
      </div>

      {loading && sessions.length === 0 ? (
        <div className="remote-empty">Cargando sesiones…</div>
      ) : sessions.length === 0 ? (
        <div className="remote-empty" style={{ gap: '12px' }}>
          <div>No hay sesiones registradas en este workspace.</div>
          {canControl && (
            <button type="button" className="btn btn-primary" onClick={onNewSession}>
              <Plus size={14} />
              <span>Iniciar nueva sesión</span>
            </button>
          )}
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
          {sessions.map((s) => {
            const sid = s.session_id;
            const active = sid === currentSessionId;
            const st = statusBadge(s.status);
            const isFull = String(s.execution_mode || s.metadata?.execution_mode || '').toLowerCase() === 'full_access';
            const when = formatWhen(s.updated_at || s.created_at);
            return (
              <button
                key={sid}
                type="button"
                onClick={() => onSelectSession?.(sid)}
                className={`remote-list-card ${active ? 'is-selected' : ''}`}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: '10px', width: '100%', minWidth: 0 }}>
                  <div style={{ flex: 1, minWidth: 0, textAlign: 'left', display: 'flex', flexDirection: 'column', gap: '5px' }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '6px', flexWrap: 'wrap' }}>
                      <span className="remote-pill" style={{ borderColor: st.color, color: st.color }}>
                        {st.label}
                      </span>
                      {isFull && (
                        <span className="remote-pill" style={{ borderColor: 'var(--bad)', color: 'var(--bad)' }}>
                          <ShieldAlert size={11} /> Full Access
                        </span>
                      )}
                      <span style={{ fontFamily: 'var(--font-mono)', fontSize: '11px', color: 'var(--muted)' }}>
                        #{String(sid).slice(0, 10)}
                      </span>
                    </div>
                    <div style={{ color: 'var(--text)', fontSize: 'var(--fs-ui)', lineHeight: 1.4, overflowWrap: 'anywhere' }}>
                      {s.goal || 'Sesión sin descripción'}
                    </div>
                    {when && (
                      <div style={{ fontSize: '11px', color: 'var(--muted)' }}>
                        {when}
                        {s.agent_name ? ` · ${s.agent_name}` : ''}
                      </div>
                    )}
                  </div>
                  <ChevronRight size={16} style={{ color: 'var(--muted)', flexShrink: 0 }} />
                </div>
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}
