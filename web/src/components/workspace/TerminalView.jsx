import React, { Suspense, useCallback, useRef, useState, useSyncExternalStore } from 'react';
import { RotateCw, RefreshCw, AlertTriangle, Keyboard, X } from 'lucide-react';
import { terminalStore as defaultTerminalStore } from './terminalInstance';

// xterm.js y sus addons se cargan en su propio chunk bajo demanda (como Monaco).
const XtermSurface = React.lazy(() => import('./XtermSurface'));

const BANNER_STYLE = {
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: 10,
  padding: '6px 12px',
  fontSize: 'var(--fs-secondary)',
  borderBottom: '1px solid var(--line)',
  background: 'var(--surface)',
  color: 'var(--text)',
  flex: 'none',
};

const FOOTER_STYLE = {
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: 10,
  padding: '8px 12px',
  fontSize: 'var(--fs-secondary)',
  borderTop: '1px solid var(--line)',
  background: 'var(--surface)',
  color: 'var(--text)',
  flex: 'none',
};

function formatKilobytes(bytes) {
  if (!bytes || bytes < 1024) return `${bytes || 0} B`;
  return `${Math.round(bytes / 1024)} KB`;
}

/**
 * Visor de una terminal interactiva (RQ-013, Fase 3).
 *
 * Envuelve `XtermSurface` (cargado de forma perezosa en su propio chunk) con:
 * - Avisos de reconexión, pérdida de turno de escritura («Tomar control») y errores de política/conexión.
 * - Estado «Proceso terminado (código N)» con botón «Reiniciar» que relanza la shell en la misma carpeta.
 * - Integración transparente con `terminalStore` (o inyectable para pruebas / contenedores).
 */
export default function TerminalView({
  workspacePath = '',
  terminal: terminalProp = null,
  terminalId: terminalIdProp = null,
  store = defaultTerminalStore,
  visible = true,
  autoFocus = true,
  onRestart,
  onClose,
  onFocus,
  onBlur,
}) {
  const getStoreSnapshot = () => store.snapshot(workspacePath);
  const snapshot = useSyncExternalStore(store.subscribe, getStoreSnapshot, getStoreSnapshot);
  const resolvedId = terminalProp?.id || terminalIdProp || snapshot.active;
  const storeEntry = snapshot.terminals.find((t) => t.id === resolvedId) || null;
  const terminal = terminalProp || storeEntry;

  if (!terminal) {
    return (
      <div style={{ flex: 1, display: 'grid', placeItems: 'center', color: 'var(--muted)', padding: 16 }}>
        No hay ninguna terminal seleccionada.
      </div>
    );
  }

  // `key={terminal.id}` reinicia el estado efímero de conexión al cambiar de terminal o tras pulsar «Reiniciar»
  return (
    <TerminalPane
      key={terminal.id}
      workspacePath={workspacePath}
      terminal={terminal}
      store={store}
      visible={visible}
      autoFocus={autoFocus}
      onRestart={onRestart}
      onClose={onClose}
      onFocus={onFocus}
      onBlur={onBlur}
    />
  );
}

function TerminalPane({
  workspacePath,
  terminal,
  store,
  visible,
  autoFocus,
  onRestart,
  onClose,
  onFocus,
  onBlur,
}) {
  const streamRef = useRef(null);
  const lastSizeRef = useRef({ cols: terminal.cols || 80, rows: terminal.rows || 24 });

  const [connStatus, setConnStatus] = useState(terminal.status === 'exited' ? 'exited' : 'connecting');
  const [connReason, setConnReason] = useState('');
  const [isWriter, setIsWriter] = useState(true);
  const [skippedBytes, setSkippedBytes] = useState(0);
  const [clipboardHint, setClipboardHint] = useState('');
  const [restarting, setRestarting] = useState(false);
  const [restartError, setRestartError] = useState('');
  const [localExit, setLocalExit] = useState(
    terminal.status === 'exited' ? { exited: true, code: terminal.exitCode ?? null } : { exited: false, code: null },
  );

  const isExited = terminal.status === 'exited' || localExit.exited;
  const exitCode = terminal.status === 'exited' ? (terminal.exitCode ?? localExit.code) : localExit.code;

  const handleStatusChange = useCallback((status, detail) => {
    setConnStatus(status);
    setConnReason(detail?.reason || '');
    if (status === 'connected') {
      setRestartError('');
      if (workspacePath && detail?.terminalStatus !== 'exited') {
        store.patch(workspacePath, terminal.id, { status: 'running', error: null });
      }
    } else if (status === 'reconnecting') {
      if (workspacePath) {
        store.patch(workspacePath, terminal.id, { status: 'reconnecting' });
      }
    } else if (status === 'gone') {
      if (workspacePath) {
        store.markGone(workspacePath, terminal.id);
      }
    } else if (status === 'rejected') {
      if (workspacePath) {
        store.patch(workspacePath, terminal.id, { status: 'error', error: detail?.reason || 'Conexión rechazada.' });
      }
    }
  }, [workspacePath, store, terminal.id]);

  const handleReady = useCallback((msg) => {
    setIsWriter(msg?.writer !== false);
    if (msg?.terminal && workspacePath) {
      store.patch(workspacePath, terminal.id, {
        shellId: msg.terminal.shell || terminal.shellId,
        shellLabel: msg.terminal.shell_label || terminal.shellLabel,
        cwd: typeof msg.terminal.cwd === 'string' ? msg.terminal.cwd : terminal.cwd,
        pid: msg.terminal.pid ?? terminal.pid,
        status: msg.terminal.status === 'exited' ? 'exited' : 'running',
        exitCode: msg.terminal.status === 'exited' ? (msg.terminal.exit_code ?? null) : null,
      });
    }
  }, [workspacePath, store, terminal.id, terminal.shellId, terminal.shellLabel, terminal.cwd, terminal.pid]);

  const handleExit = useCallback((code) => {
    setLocalExit({ exited: true, code: code ?? null });
    setConnStatus('exited');
    if (workspacePath) {
      store.markExited(workspacePath, terminal.id, code ?? null);
    }
  }, [workspacePath, store, terminal.id]);

  const handleSkipped = useCallback((bytes) => {
    setSkippedBytes((prev) => prev + bytes);
  }, []);

  const handleResize = useCallback((cols, rows) => {
    lastSizeRef.current = { cols, rows };
    if (workspacePath) {
      store.patch(workspacePath, terminal.id, { cols, rows });
    }
  }, [workspacePath, store, terminal.id]);

  const handleRestart = async () => {
    if (restarting) return;
    setRestarting(true);
    setRestartError('');
    try {
      if (onRestart) {
        await onRestart(terminal, lastSizeRef.current);
      } else if (workspacePath) {
        await store.restart(workspacePath, terminal.id, lastSizeRef.current);
      }
    } catch (err) {
      setRestartError(err?.message || 'No se pudo reiniciar la terminal.');
    } finally {
      setRestarting(false);
    }
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', width: '100%', height: '100%', minWidth: 0, minHeight: 0, background: 'var(--bg)' }}>
      {connStatus === 'reconnecting' && !isExited && (
        <div role="status" style={BANNER_STYLE}>
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8, color: 'var(--muted)' }}>
            <RefreshCw size={13} className="spin" />
            Reconectando con la terminal…
          </span>
          <button type="button" className="btn btn-secondary" style={{ padding: '2px 10px', fontSize: 'var(--fs-label)' }} onClick={() => streamRef.current?.reconnectNow()}>
            Reintentar ahora
          </button>
        </div>
      )}

      {connStatus === 'rejected' && !isExited && (
        <div role="alert" style={{ ...BANNER_STYLE, color: 'var(--bad)' }}>
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
            <AlertTriangle size={14} />
            {connReason || 'El servidor rechazó la conexión de la terminal.'}
          </span>
          {onClose && (
            <button type="button" className="btn btn-secondary" style={{ padding: '2px 10px', fontSize: 'var(--fs-label)' }} onClick={() => onClose(terminal.id)}>
              Cerrar
            </button>
          )}
        </div>
      )}

      {!isWriter && connStatus === 'connected' && !isExited && (
        <div role="status" style={BANNER_STYLE}>
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8, color: 'var(--muted)' }}>
            <Keyboard size={14} />
            Otra pestaña tiene el teclado de esta terminal (solo lectura).
          </span>
          <button
            type="button"
            className="btn btn-secondary"
            style={{ padding: '2px 10px', fontSize: 'var(--fs-label)' }}
            onClick={() => {
              if (streamRef.current?.claim()) setIsWriter(true);
            }}
          >
            Tomar control
          </button>
        </div>
      )}

      {skippedBytes > 0 && (
        <div role="status" style={{ ...BANNER_STYLE, color: 'var(--muted)' }}>
          <span>Se omitieron {formatKilobytes(skippedBytes)} de salida al superar el búfer de conexión lenta.</span>
          <button type="button" aria-label="Descartar aviso" className="btn-icon" style={{ width: 22, height: 22 }} onClick={() => setSkippedBytes(0)}>
            <X size={12} />
          </button>
        </div>
      )}

      {clipboardHint && (
        <div role="status" style={{ ...BANNER_STYLE, color: 'var(--muted)' }}>
          <span>{clipboardHint}</span>
          <button type="button" aria-label="Descartar aviso" className="btn-icon" style={{ width: 22, height: 22 }} onClick={() => setClipboardHint('')}>
            <X size={12} />
          </button>
        </div>
      )}

      <div style={{ flex: 1, minWidth: 0, minHeight: 0, position: 'relative' }}>
        <Suspense fallback={<div style={{ padding: 16, color: 'var(--muted)' }}>Cargando terminal…</div>}>
          <XtermSurface
            terminalId={terminal.id}
            visible={visible}
            autoFocus={autoFocus}
            streamRef={streamRef}
            onStatusChange={handleStatusChange}
            onReady={handleReady}
            onSkipped={handleSkipped}
            onWriterChange={setIsWriter}
            onExit={handleExit}
            onResize={handleResize}
            onClipboardHint={setClipboardHint}
            onFocus={onFocus}
            onBlur={onBlur}
          />
        </Suspense>
      </div>

      {isExited && (
        <div role="status" style={FOOTER_STYLE}>
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
            <span className={`dot ${exitCode === 0 ? '' : 'bad'}`} />
            <span>
              {exitCode === null || exitCode === undefined
                ? 'Proceso terminado'
                : `Proceso terminado (código ${exitCode})`}
            </span>
            {restartError && <span style={{ color: 'var(--bad)' }}>· {restartError}</span>}
          </span>
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
            <button
              type="button"
              className="btn btn-primary"
              disabled={restarting}
              onClick={handleRestart}
              style={{ padding: '4px 12px', fontSize: 'var(--fs-secondary)' }}
            >
              <RotateCw size={13} className={restarting ? 'spin' : undefined} />
              {restarting ? 'Reiniciando…' : 'Reiniciar'}
            </button>
            {onClose && (
              <button
                type="button"
                className="btn btn-secondary"
                onClick={() => onClose(terminal.id)}
                style={{ padding: '4px 10px', fontSize: 'var(--fs-secondary)' }}
              >
                Cerrar
              </button>
            )}
          </span>
        </div>
      )}
    </div>
  );
}
