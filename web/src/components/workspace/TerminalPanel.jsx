import React, { useCallback, useEffect, useRef, useState } from 'react';
import { AlertCircle, AppWindow, PanelRightClose, RefreshCw, Terminal, X } from 'lucide-react';
import TerminalView from './TerminalView';
import NewTerminalButton from './NewTerminalButton';
import { MAX_TERMINAL_PANEL_WIDTH, MIN_TERMINAL_PANEL_WIDTH } from '../../utils/explorerState';
import { clampTerminalPanelWidth, describeTerminalAvailability } from '../../utils/terminalWorkbench';

const ICON_BTN = {
  background: 'none',
  border: 0,
  color: 'var(--muted)',
  cursor: 'pointer',
  padding: 4,
  borderRadius: 6,
  display: 'inline-flex',
  alignItems: 'center',
  justifyContent: 'center',
};

function statusDotClass(term) {
  if (term.status === 'exited') return term.exitCode === 0 ? 'dot idle' : 'dot bad';
  if (term.status === 'error') return 'dot bad';
  if (term.status === 'reconnecting' || term.status === 'connecting') return 'dot run';
  return 'dot';
}

/**
 * Panel lateral derecho redimensionable para terminales integradas (RQ-013, Fase 4).
 *
 * Permite alternar entre varias terminales abiertas, abrir otra con el selector de shell,
 * pasarlas a pestañas del visor o ocultar el panel sin matar los procesos en el servidor.
 */
export default function TerminalPanel({
  workspacePath = '',
  containerRef = null,
  width = 460,
  terminals = [],
  activeTerminalId = null,
  capabilities = null,
  capabilitiesError = null,
  defaultShellId = null,
  opening = false,
  onSelectTerminal,
  onNewTerminal,
  onCloseTerminal,
  onMoveToTab,
  onHide,
  onWidthCommit,
  onRefreshCapabilities,
  onTerminalFocus,
  onTerminalBlur,
}) {
  const [dragWidth, setDragWidth] = useState(null);
  const [hoverHandle, setHoverHandle] = useState(false);
  const dragging = dragWidth !== null;
  const liveWidth = dragWidth ?? width;
  const liveWidthRef = useRef(liveWidth);
  useEffect(() => {
    liveWidthRef.current = liveWidth;
  }, [liveWidth]);

  const containerWidth = () => containerRef?.current?.clientWidth || 0;

  const startResize = useCallback((e) => {
    e.preventDefault();
    const startX = e.clientX;
    const startW = liveWidthRef.current;
    setDragWidth(startW);

    const onMove = (ev) => {
      const dx = startX - ev.clientX;
      const next = clampTerminalPanelWidth(startW + dx, containerWidth());
      liveWidthRef.current = next;
      setDragWidth(next);
    };
    const onUp = () => {
      const committed = liveWidthRef.current;
      setDragWidth(null);
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onUp);
      onWidthCommit?.(committed);
    };

    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onUp);
  }, [onWidthCommit]); // eslint-disable-line react-hooks/exhaustive-deps

  const handleKeyResize = (e) => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    e.preventDefault();
    const step = e.shiftKey ? 48 : 16;
    const delta = e.key === 'ArrowLeft' ? step : -step;
    const next = clampTerminalPanelWidth(liveWidthRef.current + delta, containerWidth());
    liveWidthRef.current = next;
    onWidthCommit?.(next);
  };

  const activeTerminal = terminals.find((t) => t.id === activeTerminalId) || terminals[0] || null;
  const availability = describeTerminalAvailability(capabilities, capabilitiesError);
  const defaultShellLabel = (capabilities?.shells || []).find((s) => s.id === defaultShellId)?.label || null;

  return (
    <>
      <div
        role="separator"
        aria-orientation="vertical"
        aria-label="Redimensionar panel de terminal"
        aria-valuemin={MIN_TERMINAL_PANEL_WIDTH}
        aria-valuemax={MAX_TERMINAL_PANEL_WIDTH}
        aria-valuenow={liveWidth}
        tabIndex={0}
        onPointerDown={startResize}
        onKeyDown={handleKeyResize}
        onMouseEnter={() => setHoverHandle(true)}
        onMouseLeave={() => setHoverHandle(false)}
        style={{
          width: 6,
          flexShrink: 0,
          cursor: 'col-resize',
          position: 'relative',
          background: 'transparent',
          userSelect: 'none',
          touchAction: 'none',
        }}
      >
        <div
          style={{
            position: 'absolute',
            top: 0,
            bottom: 0,
            left: 2,
            width: dragging || hoverHandle ? 2 : 1,
            background: dragging || hoverHandle ? 'var(--accent)' : 'var(--line)',
            transition: dragging ? 'none' : 'background-color 120ms',
          }}
        />
      </div>

      <aside
        aria-label="Panel de terminal"
        style={{
          width: liveWidth,
          minWidth: MIN_TERMINAL_PANEL_WIDTH,
          maxWidth: '70%',
          flexShrink: 0,
          display: 'flex',
          flexDirection: 'column',
          minHeight: 0,
          background: 'var(--bg)',
        }}
      >
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            borderBottom: '1px solid var(--line)',
            background: 'var(--bg)',
            minHeight: 33,
          }}
        >
          <div
            role="tablist"
            aria-label="Terminales abiertas"
            style={{ display: 'flex', flex: 1, minWidth: 0, overflowX: 'auto', alignItems: 'center' }}
          >
            {terminals.length === 0 ? (
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, padding: '4px 10px', fontSize: 12, color: 'var(--muted)' }}>
                <Terminal size={13} />
                Terminal
              </span>
            ) : (
              terminals.map((t) => {
                const selected = activeTerminal?.id === t.id;
                const tooltip = `${t.shellLabel || t.shellId}${t.cwd ? ` · ${t.cwd}` : ''}`;
                return (
                  <div
                    key={t.id}
                    role="tab"
                    aria-selected={selected}
                    onClick={() => onSelectTerminal?.(t.id)}
                    title={tooltip}
                    style={{
                      display: 'inline-flex',
                      alignItems: 'center',
                      gap: 6,
                      padding: '5px 9px',
                      fontSize: 12,
                      cursor: 'pointer',
                      whiteSpace: 'nowrap',
                      background: selected ? 'var(--surface)' : 'transparent',
                      color: selected ? 'var(--text)' : 'var(--muted)',
                      borderRight: '1px solid var(--line)',
                    }}
                  >
                    <span className={statusDotClass(t)} />
                    <Terminal size={12} style={{ flexShrink: 0 }} />
                    <span>{t.title}</span>
                    <button
                      type="button"
                      aria-label={`Cerrar terminal ${t.title}`}
                      onClick={(e) => {
                        e.stopPropagation();
                        onCloseTerminal?.(t.id);
                      }}
                      style={{ background: 'none', border: 0, color: 'inherit', cursor: 'pointer', padding: 1, display: 'inline-flex', opacity: 0.75 }}
                    >
                      <X size={12} />
                    </button>
                  </div>
                );
              })
            )}
          </div>

          <div style={{ display: 'inline-flex', alignItems: 'center', gap: 4, padding: '2px 6px', flexShrink: 0, borderLeft: '1px solid var(--line)' }}>
            <NewTerminalButton
              compact
              capabilities={capabilities}
              capabilitiesError={capabilitiesError}
              defaultShellId={defaultShellId}
              terminalCount={terminals.length}
              opening={opening}
              onOpenTerminal={onNewTerminal}
              onRefreshCapabilities={onRefreshCapabilities}
            />
            <button
              type="button"
              style={ICON_BTN}
              aria-label="Mover terminal a pestaña del visor"
              title="Mover a pestaña del visor"
              onClick={onMoveToTab}
            >
              <AppWindow size={14} />
            </button>
            <button
              type="button"
              style={ICON_BTN}
              aria-label="Ocultar panel de terminal"
              title="Ocultar panel (Ctrl+`)"
              onClick={onHide}
            >
              <PanelRightClose size={14} />
            </button>
          </div>
        </div>

        <div
          style={{ flex: 1, minHeight: 0, minWidth: 0, display: 'flex', flexDirection: 'column' }}
          onPointerDownCapture={onTerminalFocus}
        >
          {activeTerminal ? (
            <TerminalView
              workspacePath={workspacePath}
              terminal={activeTerminal}
              visible
              onClose={onCloseTerminal}
              onFocus={onTerminalFocus}
              onBlur={onTerminalBlur}
            />
          ) : !availability.available && availability.status !== 'loading' ? (
            <div style={{ flex: 1, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 10, padding: 20, textAlign: 'center' }}>
              <AlertCircle size={22} style={{ color: 'var(--bad)' }} />
              <div style={{ fontWeight: 600, color: 'var(--text)' }}>{availability.title}</div>
              <p style={{ color: 'var(--muted)', maxWidth: 320, lineHeight: 1.45, fontSize: 'var(--fs-secondary)' }}>
                {availability.reason}
              </p>
              {availability.hint && (
                <div style={{ padding: '7px 10px', borderRadius: 6, background: 'var(--surface)', border: '1px solid var(--line)', fontSize: 'var(--fs-code)', color: 'var(--text)', maxWidth: 340, overflowWrap: 'anywhere' }}>
                  {availability.hint}
                </div>
              )}
              {onRefreshCapabilities && (
                <button type="button" className="btn btn-secondary" style={{ fontSize: 'var(--fs-secondary)' }} onClick={onRefreshCapabilities}>
                  <RefreshCw size={13} />
                  Comprobar de nuevo
                </button>
              )}
            </div>
          ) : (
            <div style={{ flex: 1, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 10, padding: 20, textAlign: 'center', color: 'var(--muted)' }}>
              <Terminal size={22} />
              <span style={{ fontSize: 'var(--fs-secondary)' }}>No hay ninguna terminal abierta en este workspace.</span>
              {availability.available && (
                <button
                  type="button"
                  className="btn btn-primary"
                  disabled={opening}
                  onClick={() => onNewTerminal?.(defaultShellId, { rememberDefault: false })}
                  style={{ fontSize: 'var(--fs-secondary)' }}
                >
                  <Terminal size={13} />
                  {defaultShellLabel ? `Abrir ${defaultShellLabel}` : 'Nueva terminal'}
                </button>
              )}
            </div>
          )}
        </div>
      </aside>
    </>
  );
}
