import React from 'react';
import { FolderOpen, RefreshCw, Star, CheckCircle2, AlertCircle } from 'lucide-react';

function shortPath(p) {
  if (!p) return '';
  if (p.length <= 48) return p;
  return `…${p.slice(-46)}`;
}

/**
 * Pestaña Workspaces de la PWA móvil (AR-05 · D7).
 * Solo muestra workspaces conocidos (favoritos y recientes) en modo lectura;
 * elegir uno cambia el contexto de la PWA sin tocar el workspace activo del escritorio.
 */
export default function RemoteWorkspacesTab({
  workspaces = [],
  selectedPath = '',
  loading = false,
  error = '',
  onSelect,
  onRefresh,
}) {
  const favorites = workspaces.filter((w) => w.pinned);
  const recents = workspaces.filter((w) => !w.pinned);

  const renderCard = (ws) => {
    const isSelected = ws.path === selectedPath;
    const missing = ws.exists === false;
    return (
      <button
        key={ws.path}
        type="button"
        disabled={missing}
        onClick={() => onSelect?.(ws)}
        className={`remote-list-card ${isSelected ? 'is-selected' : ''}`}
        style={{ opacity: missing ? 0.5 : 1 }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: '10px', width: '100%', minWidth: 0 }}>
          {ws.pinned ? (
            <Star size={15} style={{ color: 'var(--accent)', flexShrink: 0 }} />
          ) : (
            <FolderOpen size={15} style={{ color: 'var(--muted)', flexShrink: 0 }} />
          )}
          <div style={{ flex: 1, minWidth: 0, textAlign: 'left' }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: '6px', flexWrap: 'wrap' }}>
              <span style={{ fontWeight: 600, color: 'var(--text)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                {ws.alias || ws.name || ws.path}
              </span>
              {ws.slot && (
                <span className="remote-pill">#{ws.slot}</span>
              )}
              {ws.is_active && (
                <span className="remote-pill" style={{ borderColor: 'var(--ok)', color: 'var(--ok)' }}>
                  Activo en escritorio
                </span>
              )}
              {missing && (
                <span className="remote-pill" style={{ borderColor: 'var(--bad)', color: 'var(--bad)' }}>
                  No disponible
                </span>
              )}
            </div>
            <div style={{ fontFamily: 'var(--font-mono)', fontSize: '11px', color: 'var(--muted)', marginTop: '3px', overflowWrap: 'anywhere' }}>
              {shortPath(ws.path)}
            </div>
          </div>
          {isSelected && <CheckCircle2 size={17} style={{ color: 'var(--accent)', flexShrink: 0 }} />}
        </div>
      </button>
    );
  };

  return (
    <div className="remote-tab-page">
      <div className="remote-section-head">
        <div>
          <h2 style={{ fontSize: '16px', fontWeight: 600 }}>Workspaces conocidos</h2>
          <p style={{ fontSize: 'var(--fs-secondary)', color: 'var(--muted)' }}>
            Elige un proyecto para consultar sus sesiones o lanzar misiones sin cambiar el escritorio.
          </p>
        </div>
        <button type="button" className="btn btn-secondary" onClick={onRefresh} disabled={loading} aria-label="Actualizar workspaces">
          <RefreshCw size={14} />
        </button>
      </div>

      {error && (
        <div role="alert" className="remote-alert-bad">
          <AlertCircle size={15} style={{ flexShrink: 0 }} />
          <span>{error}</span>
        </div>
      )}

      {loading && workspaces.length === 0 ? (
        <div className="remote-empty">Cargando workspaces conocidos…</div>
      ) : workspaces.length === 0 ? (
        <div className="remote-empty">
          No hay workspaces registrados todavía en el escritorio. Abre un proyecto en PRAXEON para que aparezca aquí.
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
          {favorites.length > 0 && (
            <section style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
              <div className="remote-group-label">Favoritos ({favorites.length})</div>
              {favorites.map(renderCard)}
            </section>
          )}
          {recents.length > 0 && (
            <section style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
              <div className="remote-group-label">Recientes ({recents.length})</div>
              {recents.map(renderCard)}
            </section>
          )}
        </div>
      )}
    </div>
  );
}
