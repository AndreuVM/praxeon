import React from 'react';
import { renderToString } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

import {
  DEFAULT_TERMINAL_PANEL_WIDTH,
  MAX_TERMINAL_PANEL_WIDTH,
  MIN_TERMINAL_PANEL_WIDTH,
  emptyTerminalLayout,
} from './explorerState.js';
import { isTerminalToggleShortcut } from './terminalKeys.js';
import {
  DEFAULT_SHELL_STORAGE_KEY,
  clampTerminalPanelWidth,
  createShellPrefsStore,
  describeTerminalAvailability,
  resolveCtrlBacktickAction,
  resolveDefaultShell,
  resolveEffectiveViewerFocus,
  toggleTerminalPlacement,
} from './terminalWorkbench.js';
import NewTerminalButton from '../components/workspace/NewTerminalButton.jsx';
import TerminalPanel from '../components/workspace/TerminalPanel.jsx';
import FileViewer from '../components/workspace/FileViewer.jsx';
import FilesView from '../components/views/FilesView.jsx';
import { viewerStore } from '../components/workspace/viewerInstance.js';

const memoryStorage = (initial = {}) => {
  const data = { ...initial };
  return {
    data,
    getItem: (k) => (k in data ? data[k] : null),
    setItem: (k, v) => { data[k] = String(v); },
    removeItem: (k) => { delete data[k]; },
  };
};

describe('terminalWorkbench: preferencia de shell por defecto', () => {
  it('recuerda y recupera solo identificadores válidos de shell', () => {
    const storage = memoryStorage();
    const prefs = createShellPrefsStore(storage);

    expect(prefs.load()).toBeNull();
    expect(prefs.save('git-bash')).toBe('git-bash');
    expect(prefs.load()).toBe('git-bash');
    expect(storage.data[DEFAULT_SHELL_STORAGE_KEY]).toBe('git-bash');

    // Rechaza rutas de ejecutables o argumentos
    expect(prefs.save('C:\\Windows\\cmd.exe')).toBeNull();
    expect(prefs.save('/bin/bash -c evil')).toBeNull();
    expect(prefs.load()).toBe('git-bash');

    prefs.clear();
    expect(prefs.load()).toBeNull();
  });

  it('tolera almacenamiento nulo o que lanza QuotaExceededError', () => {
    const throwing = {
      getItem: () => { throw new Error('blocked'); },
      setItem: () => { throw new Error('quota'); },
      removeItem: () => { throw new Error('blocked'); },
    };
    const prefs = createShellPrefsStore(throwing);
    expect(prefs.load()).toBeNull();
    expect(() => prefs.save('pwsh')).not.toThrow();
    expect(() => prefs.clear()).not.toThrow();
    expect(createShellPrefsStore(null).load()).toBeNull();
  });

  it('elige la shell recordada si sigue detectada; si no, cae en default_shell o la primera', () => {
    const caps = {
      shells: [
        { id: 'pwsh', label: 'PowerShell 7' },
        { id: 'powershell', label: 'Windows PowerShell' },
        { id: 'cmd', label: 'Símbolo del sistema (CMD)' },
        { id: 'git-bash', label: 'Git Bash' },
      ],
      default_shell: 'pwsh',
    };

    expect(resolveDefaultShell(caps, 'git-bash')).toBe('git-bash');
    expect(resolveDefaultShell(caps, 'wsl')).toBe('pwsh');
    expect(resolveDefaultShell(caps, null)).toBe('pwsh');
    expect(resolveDefaultShell({ shells: [{ id: 'bash', label: 'Bash' }], default_shell: 'missing' }, null)).toBe('bash');
    expect(resolveDefaultShell({ shells: [] }, 'pwsh')).toBeNull();
  });
});

describe('terminalWorkbench: diagnóstico de disponibilidad (PRAXEON_TERMINAL=0 / sin PTY)', () => {
  it('clasifica cada estado con una explicación clara para el operador', () => {
    expect(describeTerminalAvailability(null, null).status).toBe('loading');

    const disabled = describeTerminalAvailability({ enabled: false, pty_available: true, shells: [] });
    expect(disabled.available).toBe(false);
    expect(disabled.status).toBe('disabled');
    expect(disabled.reason).toContain('PRAXEON_TERMINAL=0');

    const noPty = describeTerminalAvailability({
      enabled: true,
      pty_available: false,
      install_hint: 'pip install "praxeon[terminal]"',
      shells: [],
    });
    expect(noPty.available).toBe(false);
    expect(noPty.status).toBe('no-pty');
    expect(noPty.hint).toContain('praxeon[terminal]');

    const remote = describeTerminalAvailability({ enabled: false, remote_blocked: true, shells: [] });
    expect(remote.available).toBe(false);
    expect(remote.status).toBe('remote');

    const noShells = describeTerminalAvailability({ enabled: true, pty_available: true, shells: [] });
    expect(noShells.available).toBe(false);
    expect(noShells.status).toBe('no-shells');

    const errState = describeTerminalAvailability(null, new Error('Servidor desconectado'));
    expect(errState.available).toBe(false);
    expect(errState.status).toBe('error');
    expect(errState.reason).toContain('Servidor desconectado');

    const ready = describeTerminalAvailability({
      enabled: true,
      pty_available: true,
      shells: [{ id: 'pwsh', label: 'PowerShell 7' }],
    });
    expect(ready.available).toBe(true);
    expect(ready.status).toBe('ready');
  });
});

describe('terminalWorkbench: acoplamiento, ancho, Ctrl+` y foco del visor', () => {
  it('clampTerminalPanelWidth acota al rango permitido y respeta espacio mínimo del visor', () => {
    expect(clampTerminalPanelWidth(100, 1200)).toBe(MIN_TERMINAL_PANEL_WIDTH);
    expect(clampTerminalPanelWidth(2000, 2000)).toBe(MAX_TERMINAL_PANEL_WIDTH);
    expect(clampTerminalPanelWidth(900, 900)).toBe(900 - 280);
    expect(clampTerminalPanelWidth(NaN, 1200)).toBe(DEFAULT_TERMINAL_PANEL_WIDTH);
  });

  it('toggleTerminalPlacement pasa de panel lateral a pestaña del visor y viceversa conservando el ancho', () => {
    const start = { ...emptyTerminalLayout(), panelWidth: 540, panelOpen: true };
    const asTab = toggleTerminalPlacement(start);
    expect(asTab).toEqual({ placement: 'tab', panelOpen: false, panelWidth: 540, viewerFocus: 'terminal' });

    const backToPanel = toggleTerminalPlacement(asTab);
    expect(backToPanel).toEqual({ placement: 'panel', panelOpen: true, panelWidth: 540, viewerFocus: 'file' });
  });

  it('resolveCtrlBacktickAction oculta si el panel está abierto, lo muestra si está oculto y abre shell solo si no hay ninguna', () => {
    const hidden = { ...emptyTerminalLayout(), placement: 'panel', panelOpen: false };
    expect(resolveCtrlBacktickAction(hidden, 0)).toEqual({
      nextLayout: { ...hidden, panelOpen: true },
      shouldAutoOpen: true,
    });
    expect(resolveCtrlBacktickAction(hidden, 2)).toEqual({
      nextLayout: { ...hidden, panelOpen: true },
      shouldAutoOpen: false,
    });

    const open = { ...emptyTerminalLayout(), placement: 'panel', panelOpen: true };
    expect(resolveCtrlBacktickAction(open, 1)).toEqual({
      nextLayout: { ...open, panelOpen: false },
      shouldAutoOpen: false,
    });
    expect(resolveCtrlBacktickAction(open, 1, { forceShow: true })).toEqual({
      nextLayout: { ...open, panelOpen: true },
      shouldAutoOpen: false,
    });

    const inTab = { ...emptyTerminalLayout(), placement: 'tab', panelOpen: false, viewerFocus: 'terminal' };
    expect(resolveCtrlBacktickAction(inTab, 1)).toEqual({
      nextLayout: { ...inTab, placement: 'panel', panelOpen: true, viewerFocus: 'file' },
      shouldAutoOpen: false,
    });
  });

  it('resolveEffectiveViewerFocus cambia limpiamente entre pestañas de archivo y terminal sin dejar pantalla rota', () => {
    expect(resolveEffectiveViewerFocus({ placement: 'panel', viewerFocus: 'terminal', fileTabCount: 0, terminalCount: 2 })).toBe('file');
    expect(resolveEffectiveViewerFocus({ placement: 'tab', viewerFocus: 'terminal', fileTabCount: 2, terminalCount: 1 })).toBe('terminal');
    expect(resolveEffectiveViewerFocus({ placement: 'tab', viewerFocus: 'terminal', fileTabCount: 2, terminalCount: 0 })).toBe('file');
    expect(resolveEffectiveViewerFocus({ placement: 'tab', viewerFocus: 'file', fileTabCount: 0, terminalCount: 1 })).toBe('terminal');
    expect(resolveEffectiveViewerFocus({ placement: 'tab', viewerFocus: 'file', fileTabCount: 1, terminalCount: 1 })).toBe('file');
  });

  it('isTerminalToggleShortcut reconoce Ctrl+` de forma estricta', () => {
    const ev = (o) => ({ type: 'keydown', ctrlKey: false, shiftKey: false, altKey: false, metaKey: false, key: '', code: '', ...o });
    expect(isTerminalToggleShortcut(ev({ ctrlKey: true, code: 'Backquote', key: '`' }))).toBe(true);
    expect(isTerminalToggleShortcut(ev({ ctrlKey: true, code: 'BracketLeft', key: '`' }))).toBe(true);
    expect(isTerminalToggleShortcut(ev({ ctrlKey: true, shiftKey: true, code: 'Backquote', key: '~' }))).toBe(false);
    expect(isTerminalToggleShortcut(ev({ altKey: true, code: 'Backquote', key: '`' }))).toBe(false);
    expect(isTerminalToggleShortcut({ type: 'keyup', ctrlKey: true, code: 'Backquote', key: '`' })).toBe(false);
  });
});

describe('Integración UI Fase 4 — smoke tests de renderizado SSR', () => {
  const sampleCaps = {
    enabled: true,
    pty_available: true,
    max_terminals: 6,
    default_shell: 'pwsh',
    shells: [
      { id: 'pwsh', label: 'PowerShell 7' },
      { id: 'cmd', label: 'Símbolo del sistema (CMD)' },
      { id: 'git-bash', label: 'Git Bash' },
    ],
  };

  it('renderiza NewTerminalButton en modo listo, desactivado (PRAXEON_TERMINAL=0) y sin PTY', () => {
    const readyHtml = renderToString(
      React.createElement(NewTerminalButton, {
        capabilities: sampleCaps,
        defaultShellId: 'pwsh',
        onOpenTerminal: () => {},
      }),
    );
    expect(readyHtml).toContain('Nueva terminal');
    expect(readyHtml).toContain('Elegir shell');

    const disabledHtml = renderToString(
      React.createElement(NewTerminalButton, {
        capabilities: { enabled: false, pty_available: true, shells: [] },
        onOpenTerminal: () => {},
      }),
    );
    expect(disabledHtml).toContain('PRAXEON_TERMINAL=0');

    const noPtyHtml = renderToString(
      React.createElement(NewTerminalButton, {
        capabilities: { enabled: true, pty_available: false, install_hint: 'pip install "praxeon[terminal]"', shells: [] },
        onOpenTerminal: () => {},
      }),
    );
    expect(noPtyHtml).toContain('pseudoterminal');
  });

  it('renderiza TerminalPanel con estado vacío, desactivado y con terminales abiertas', () => {
    const disabledPanel = renderToString(
      React.createElement(TerminalPanel, {
        workspacePath: '/ws/demo',
        capabilities: { enabled: false, pty_available: true, shells: [] },
        terminals: [],
      }),
    );
    expect(disabledPanel).toContain('Terminal desactivada');
    expect(disabledPanel).toContain('PRAXEON_TERMINAL=0');

    const withTerms = renderToString(
      React.createElement(TerminalPanel, {
        workspacePath: '/ws/demo',
        capabilities: sampleCaps,
        defaultShellId: 'pwsh',
        terminals: [
          { id: 'term_1', shellId: 'pwsh', shellLabel: 'PowerShell 7', title: 'PowerShell 7', cwd: 'src', status: 'running' },
          { id: 'term_2', shellId: 'git-bash', shellLabel: 'Git Bash', title: 'Git Bash', cwd: '', status: 'exited', exitCode: 0 },
        ],
        activeTerminalId: 'term_1',
      }),
    );
    expect(withTerms).toContain('PowerShell 7');
    expect(withTerms).toContain('Git Bash');
    expect(withTerms).toContain('Mover terminal a pestaña del visor');
  });

  it('FileViewer muestra pestañas de terminal en modo tab sin mezclar el estado de guardado de viewerStore', () => {
    const unsavedBefore = viewerStore.unsaved();
    const html = renderToString(
      React.createElement(FileViewer, {
        workspacePath: '/ws/tab-smoke',
        terminalPlacement: 'tab',
        viewerFocus: 'terminal',
        capabilities: sampleCaps,
        defaultShellId: 'pwsh',
        terminals: [
          { id: 'term_tab_1', shellId: 'pwsh', shellLabel: 'PowerShell 7', title: 'PowerShell 7 · web', cwd: 'web', status: 'running', pid: 4321 },
        ],
        activeTerminalId: 'term_tab_1',
        onNewTerminal: () => {},
        onTogglePlacement: () => {},
      }),
    );
    expect(html).toContain('PowerShell 7 · web');
    expect(html).toContain('Panel lateral');
    expect(html).toContain('PID 4321');
    expect(viewerStore.unsaved()).toEqual(unsavedBefore);
  });

  it('FilesView renderiza correctamente el conjunto explorador + visor + barra de terminal', () => {
    const html = renderToString(
      React.createElement(FilesView, { workspace: { path: '/ws/files-smoke', name: 'DemoWS' } }),
    );
    expect(html).toContain('DemoWS');
    expect(html).toContain('Nueva terminal');
  });
});
