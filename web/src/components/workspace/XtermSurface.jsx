import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Terminal } from '@xterm/xterm';
import { FitAddon } from '@xterm/addon-fit';
import { WebLinksAddon } from '@xterm/addon-web-links';
import '@xterm/xterm/css/xterm.css';

import { connectTerminalStream, latin1ToBytes } from '../../services/terminal';
import { openExternalUrl } from '../../utils/safeExternalLink';
import { classifyTerminalKey } from '../../utils/terminalKeys';
import { readTerminalTheme } from '../../utils/terminalTheme';

const IS_MAC = typeof navigator !== 'undefined' && /Mac|iPhone|iPad/i.test(navigator.platform || navigator.userAgent || '');

const MENU_STYLE = {
  position: 'fixed',
  zIndex: 120,
  minWidth: 184,
  padding: 4,
  borderRadius: 'var(--r-ui)',
  border: '1px solid var(--line)',
  background: 'var(--surface)',
  color: 'var(--text)',
  boxShadow: 'var(--shadow-overlay)',
  display: 'flex',
  flexDirection: 'column',
  gap: 2,
  fontSize: 'var(--fs-secondary)',
};

const MENU_ITEM_STYLE = {
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: 16,
  width: '100%',
  padding: '6px 10px',
  border: 0,
  borderRadius: 6,
  background: 'transparent',
  color: 'inherit',
  textAlign: 'left',
  cursor: 'pointer',
};

function MenuButton({ label, shortcut, disabled = false, onClick }) {
  const [hover, setHover] = useState(false);
  return (
    <button
      type="button"
      role="menuitem"
      disabled={disabled}
      onClick={onClick}
      onMouseEnter={() => setHover(true)}
      onMouseLeave={() => setHover(false)}
      style={{
        ...MENU_ITEM_STYLE,
        background: hover && !disabled ? 'var(--hover)' : 'transparent',
        opacity: disabled ? 0.45 : 1,
        cursor: disabled ? 'not-allowed' : 'pointer',
      }}
    >
      <span>{label}</span>
      {shortcut && <span style={{ color: 'var(--muted)', fontSize: 'var(--fs-label)', fontFamily: 'var(--font-mono)' }}>{shortcut}</span>}
    </button>
  );
}

/**
 * Superficie xterm.js en su propio chunk (se carga con `React.lazy` desde `TerminalView`).
 *
 * Conecta con `/v1/terminal/{id}/stream` vía ticket efímero, sincroniza el tema con las variables CSS,
 * ajusta tamaño con `ResizeObserver` + `FitAddon`, gestiona copiar/pegar sin interceptar `Ctrl+C`
 * y abre enlaces externos solo mediante `openExternalUrl` (nunca navegando la ventana).
 */
export default function XtermSurface({
  terminalId,
  visible = true,
  autoFocus = true,
  streamRef: externalStreamRef = null,
  onStatusChange,
  onReady,
  onSkipped,
  onWriterChange,
  onExit,
  onResize,
  onClipboardHint,
  onFocus,
  onBlur,
}) {
  const hostRef = useRef(null);
  const termRef = useRef(null);
  const fitRef = useRef(null);
  const streamRef = useRef(null);
  const lastSizeRef = useRef({ cols: 0, rows: 0 });
  const callbacksRef = useRef({ onStatusChange, onReady, onSkipped, onWriterChange, onExit, onResize, onClipboardHint, onFocus, onBlur });
  const [menu, setMenu] = useState(null); // { x, y, hasSelection }

  useEffect(() => {
    callbacksRef.current = { onStatusChange, onReady, onSkipped, onWriterChange, onExit, onResize, onClipboardHint, onFocus, onBlur };
  });

  const copySelection = useCallback(async () => {
    const term = termRef.current;
    if (!term || !term.hasSelection()) return false;
    const text = term.getSelection();
    if (!text) return false;
    if (typeof navigator === 'undefined' || typeof navigator.clipboard?.writeText !== 'function') {
      callbacksRef.current.onClipboardHint?.('El portapapeles no está disponible en este entorno.');
      return false;
    }
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      callbacksRef.current.onClipboardHint?.('El navegador bloqueó el acceso al portapapeles.');
      return false;
    }
  }, []);

  const pasteClipboard = useCallback(async () => {
    const term = termRef.current;
    if (!term) return false;
    if (typeof navigator === 'undefined' || typeof navigator.clipboard?.readText !== 'function') {
      callbacksRef.current.onClipboardHint?.('No se pudo leer el portapapeles; prueba con Ctrl+Shift+V.');
      return false;
    }
    try {
      const text = await navigator.clipboard.readText();
      if (text) term.paste(text);
      return true;
    } catch {
      callbacksRef.current.onClipboardHint?.('No se pudo leer el portapapeles; prueba con Ctrl+Shift+V.');
      return false;
    }
  }, []);

  const fitAndSync = useCallback(() => {
    const el = hostRef.current;
    const term = termRef.current;
    const fitAddon = fitRef.current;
    if (!el || !term || !fitAddon) return null;
    if (el.clientWidth < 16 || el.clientHeight < 16) return null;
    try {
      fitAddon.fit();
    } catch {
      return null;
    }
    const { cols, rows } = term;
    if (cols > 0 && rows > 0 && (cols !== lastSizeRef.current.cols || rows !== lastSizeRef.current.rows)) {
      lastSizeRef.current = { cols, rows };
      streamRef.current?.resize(cols, rows);
      callbacksRef.current.onResize?.(cols, rows);
    }
    return cols > 0 && rows > 0 ? { cols, rows } : null;
  }, []);

  // Ciclo de vida principal de xterm.js + WebSocket + ResizeObserver + tema reactivo
  useEffect(() => {
    const container = hostRef.current;
    if (!container || !terminalId) return undefined;

    const initialTheme = readTerminalTheme(container);
    const term = new Terminal({
      cursorBlink: true,
      fontFamily: initialTheme.fontFamily,
      fontSize: 13,
      lineHeight: 1.25,
      scrollback: 5000,
      theme: initialTheme.theme,
      allowProposedApi: false,
      linkHandler: {
        allowNonHttpProtocols: false,
        activate: (event, uri) => {
          event?.preventDefault?.();
          openExternalUrl(uri);
        },
      },
    });

    const fitAddon = new FitAddon();
    const webLinksAddon = new WebLinksAddon((event, uri) => {
      event?.preventDefault?.();
      openExternalUrl(uri);
    });

    term.loadAddon(fitAddon);
    term.loadAddon(webLinksAddon);
    term.open(container);

    termRef.current = term;
    fitRef.current = fitAddon;
    lastSizeRef.current = { cols: 0, rows: 0 };

    // Copiar/pegar sin interceptar Ctrl+C (que siempre debe interrumpir el proceso en la shell)
    term.attachCustomKeyEventHandler((event) => {
      const action = classifyTerminalKey(event, { isMac: IS_MAC, hasSelection: term.hasSelection() });
      if (action === 'copy') {
        event.preventDefault();
        copySelection();
        return false;
      }
      if (action === 'paste') {
        event.preventDefault();
        pasteClipboard();
        return false;
      }
      if (action === 'bubble') {
        return false;
      }
      return true;
    });

    const initialSize = fitAndSync();

    const stream = connectTerminalStream(
      terminalId,
      {
        onStatus: (status, detail) => callbacksRef.current.onStatusChange?.(status, detail),
        onReady: (msg) => {
          // En reconexión el servidor reenvía el búfer completo: limpiar antes para no duplicar pantalla
          if (msg?.reconnected) term.reset();
          callbacksRef.current.onReady?.(msg);
          const fitted = fitAndSync();
          if (fitted && msg?.writer !== false) {
            streamRef.current?.resize(fitted.cols, fitted.rows);
          }
        },
        onOutput: (bytes) => term.write(bytes),
        onSkipped: (bytes) => callbacksRef.current.onSkipped?.(bytes),
        onWriterChange: (active) => callbacksRef.current.onWriterChange?.(active),
        onExit: (code) => callbacksRef.current.onExit?.(code),
      },
      { initialSize },
    );

    streamRef.current = stream;
    if (externalStreamRef) externalStreamRef.current = stream;

    const dataSub = term.onData((data) => stream.sendInput(data));
    const binarySub = term.onBinary((bin) => stream.sendInput(latin1ToBytes(bin)));

    // Redimensionado con ResizeObserver (coalescido en requestAnimationFrame)
    let rafId = 0;
    const scheduleFit = () => {
      if (rafId) cancelAnimationFrame(rafId);
      rafId = requestAnimationFrame(() => {
        rafId = 0;
        fitAndSync();
      });
    };
    const resizeObserver = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(scheduleFit) : null;
    resizeObserver?.observe(container);

    // Sincronizar tema cuando cambian las variables CSS o el esquema de color claro/oscuro
    const applyTheme = () => {
      const next = readTerminalTheme(container);
      term.options.theme = next.theme;
      term.options.fontFamily = next.fontFamily;
    };
    const themeObserver = typeof MutationObserver !== 'undefined' && typeof document !== 'undefined'
      ? new MutationObserver(applyTheme)
      : null;
    if (themeObserver && document.documentElement) {
      themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['class', 'style', 'data-theme'] });
    }
    const mediaQuery = typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      ? window.matchMedia('(prefers-color-scheme: dark)')
      : null;
    mediaQuery?.addEventListener?.('change', applyTheme);

    if (autoFocus && visible) {
      requestAnimationFrame(() => term.focus());
    }

    return () => {
      if (rafId) cancelAnimationFrame(rafId);
      resizeObserver?.disconnect();
      themeObserver?.disconnect();
      mediaQuery?.removeEventListener?.('change', applyTheme);
      dataSub.dispose();
      binarySub.dispose();
      stream.close();
      if (externalStreamRef && externalStreamRef.current === stream) externalStreamRef.current = null;
      streamRef.current = null;
      fitRef.current = null;
      termRef.current = null;
      term.dispose();
    };
    // `visible` y `autoFocus` se gestionan aparte para no reconectar al ocultar/mostrar la pestaña
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [terminalId, copySelection, pasteClipboard, fitAndSync, externalStreamRef]);

  // Al volver a hacerse visible la pestaña o panel: recalcular tamaño y enfocar
  useEffect(() => {
    if (!visible) return;
    const raf = requestAnimationFrame(() => {
      fitAndSync();
      if (autoFocus) termRef.current?.focus();
    });
    return () => cancelAnimationFrame(raf);
  }, [visible, autoFocus, fitAndSync]);

  // Cerrar el menú contextual al hacer clic fuera, pulsar Escape o perder el foco
  useEffect(() => {
    if (!menu) return undefined;
    const closeMenu = () => setMenu(null);
    const onKeyDown = (e) => {
      if (e.key === 'Escape') closeMenu();
    };
    window.addEventListener('pointerdown', closeMenu);
    window.addEventListener('blur', closeMenu);
    window.addEventListener('keydown', onKeyDown);
    return () => {
      window.removeEventListener('pointerdown', closeMenu);
      window.removeEventListener('blur', closeMenu);
      window.removeEventListener('keydown', onKeyDown);
    };
  }, [menu]);

  const handleContextMenu = useCallback((e) => {
    e.preventDefault();
    const maxX = typeof window !== 'undefined' ? Math.max(8, window.innerWidth - 200) : e.clientX;
    const maxY = typeof window !== 'undefined' ? Math.max(8, window.innerHeight - 170) : e.clientY;
    setMenu({
      x: Math.min(e.clientX, maxX),
      y: Math.min(e.clientY, maxY),
      hasSelection: Boolean(termRef.current?.hasSelection()),
    });
  }, []);

  const runMenuAction = (fn) => {
    setMenu(null);
    fn();
    termRef.current?.focus();
  };

  return (
    <div
      style={{ position: 'relative', width: '100%', height: '100%', minWidth: 0, minHeight: 0, background: 'var(--bg)' }}
      onContextMenu={handleContextMenu}
      onFocus={() => callbacksRef.current.onFocus?.()}
      onBlur={(e) => {
        if (!e.currentTarget.contains(e.relatedTarget)) {
          callbacksRef.current.onBlur?.();
        }
      }}
    >
      <div
        ref={hostRef}
        data-terminal-surface={terminalId}
        style={{ width: '100%', height: '100%', padding: '6px 8px', overflow: 'hidden' }}
      />
      {menu && (
        <div
          role="menu"
          aria-label="Acciones de la terminal"
          style={{ ...MENU_STYLE, left: menu.x, top: menu.y }}
          onPointerDown={(e) => e.stopPropagation()}
        >
          <MenuButton
            label="Copiar"
            shortcut={IS_MAC ? '⌘C' : 'Ctrl+Shift+C'}
            disabled={!menu.hasSelection}
            onClick={() => runMenuAction(() => copySelection())}
          />
          <MenuButton
            label="Pegar"
            shortcut={IS_MAC ? '⌘V' : 'Ctrl+Shift+V'}
            onClick={() => runMenuAction(() => pasteClipboard())}
          />
          <div style={{ height: 1, background: 'var(--line)', margin: '2px 6px' }} />
          <MenuButton
            label="Seleccionar todo"
            onClick={() => runMenuAction(() => termRef.current?.selectAll())}
          />
          <MenuButton
            label="Limpiar pantalla"
            onClick={() => runMenuAction(() => termRef.current?.clear())}
          />
        </div>
      )}
    </div>
  );
}
