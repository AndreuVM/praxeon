// Lógica pura de integración de la terminal en la vista Archivos (RQ-013, Fase 4, plan §2).
//
// Cubre:
// - Preferencia de shell por defecto recordada en `localStorage` (solo el identificador fijo, jamás rutas).
// - Diagnóstico legible cuando la terminal está desactivada (`PRAXEON_TERMINAL=0`), falta el PTY o hay cliente remoto.
// - Transiciones de acoplamiento (pestaña del visor ↔ panel lateral derecho), ancho redimensionable y atajo `Ctrl+\``.
// - Selección efectiva entre pestañas de archivo y de terminal sin mezclar `terminalStore` con `viewerStore`.

import {
  DEFAULT_TERMINAL_PANEL_WIDTH,
  MAX_TERMINAL_PANEL_WIDTH,
  MIN_TERMINAL_PANEL_WIDTH,
  sanitizeTerminalLayout,
} from './explorerState.js';
import { isValidShellId } from './terminalState.js';

export const DEFAULT_SHELL_STORAGE_KEY = 'praxeon:terminal:default-shell:v1';
export const MIN_VIEWER_WIDTH_PX = 280;

const defaultLocalStorage = () => {
  try {
    return typeof window !== 'undefined' ? window.localStorage : null;
  } catch {
    return null;
  }
};

/**
 * Preferencia de shell por defecto (p. ej. `pwsh`, `powershell`, `cmd`, `git-bash`, `wsl`).
 * Solo persiste identificadores fijos válidos; ignora valores corruptos o fallos de cuota.
 */
export function createShellPrefsStore(storage = defaultLocalStorage()) {
  return {
    load() {
      try {
        const raw = storage?.getItem(DEFAULT_SHELL_STORAGE_KEY);
        return isValidShellId(raw) ? raw : null;
      } catch {
        return null;
      }
    },
    save(shellId) {
      if (!isValidShellId(shellId)) return null;
      try {
        storage?.setItem(DEFAULT_SHELL_STORAGE_KEY, shellId);
      } catch {
        /* almacenamiento bloqueado o cuota llena */
      }
      return shellId;
    },
    clear() {
      try {
        storage?.removeItem?.(DEFAULT_SHELL_STORAGE_KEY);
      } catch {
        /* noop */
      }
    },
  };
}

export const shellPrefsStore = createShellPrefsStore();

/** Elige la shell por defecto efectiva entre la recordada por el usuario y las detectadas en el servidor. */
export function resolveDefaultShell(capabilities, savedShellId = null) {
  const shells = Array.isArray(capabilities?.shells) ? capabilities.shells : [];
  if (shells.length === 0) return null;
  const ids = new Set(shells.map((s) => s?.id).filter(isValidShellId));
  if (isValidShellId(savedShellId) && ids.has(savedShellId)) return savedShellId;
  if (isValidShellId(capabilities?.default_shell) && ids.has(capabilities.default_shell)) return capabilities.default_shell;
  const first = shells.find((s) => isValidShellId(s?.id));
  return first ? first.id : null;
}

/** Explica el estado de disponibilidad de la terminal para mostrarlo en el botón o panel en vez de fallar. */
export function describeTerminalAvailability(capabilities, loadError = null) {
  if (loadError) {
    const message = typeof loadError === 'string' ? loadError : (loadError?.message || 'No se pudo consultar el estado de la terminal.');
    return {
      available: false,
      status: 'error',
      title: 'Terminal no disponible',
      reason: message,
      hint: 'Comprueba que el servidor local de PRAXEON está en marcha y vuelve a intentarlo.',
    };
  }
  if (!capabilities) {
    return {
      available: false,
      status: 'loading',
      title: 'Comprobando terminal…',
      reason: 'Consultando los intérpretes disponibles en este equipo…',
      hint: null,
    };
  }
  if (capabilities.remote_blocked) {
    return {
      available: false,
      status: 'remote',
      title: 'Solo en el escritorio local',
      reason: 'La terminal integrada solo está disponible desde el escritorio local de PRAXEON.',
      hint: null,
    };
  }
  if (capabilities.enabled === false) {
    return {
      available: false,
      status: 'disabled',
      title: 'Terminal desactivada en el servidor',
      reason: 'El servidor tiene la terminal integrada desactivada mediante PRAXEON_TERMINAL=0.',
      hint: 'Quita PRAXEON_TERMINAL=0 (o fíjala a 1) y reinicia el servidor local para habilitarla.',
    };
  }
  if (capabilities.pty_available === false) {
    return {
      available: false,
      status: 'no-pty',
      title: 'Falta soporte de pseudoterminal (PTY)',
      reason: 'Este equipo no dispone del backend de pseudoterminal real necesario (ConPTY en Windows o pty en POSIX).',
      hint: capabilities.install_hint || 'Instala el extra de terminal con: pip install "praxeon[terminal]" y reinicia PRAXEON.',
    };
  }
  const shells = Array.isArray(capabilities.shells) ? capabilities.shells : [];
  if (shells.length === 0) {
    return {
      available: false,
      status: 'no-shells',
      title: 'No se detectó ningún shell',
      reason: 'No se encontró ningún intérprete de comandos compatible en este equipo.',
      hint: 'Comprueba tu variable PATH o instala PowerShell, Git Bash o bash.',
    };
  }
  return {
    available: true,
    status: 'ready',
    title: 'Terminal lista',
    reason: '',
    hint: null,
  };
}

/** Acota el ancho del panel lateral derecho para no aplastar el visor de archivos ni exceder los límites. */
export function clampTerminalPanelWidth(width, containerWidth = 0) {
  const numeric = typeof width === 'number' && Number.isFinite(width) ? Math.round(width) : DEFAULT_TERMINAL_PANEL_WIDTH;
  const maxByContainer = containerWidth > 0
    ? Math.max(MIN_TERMINAL_PANEL_WIDTH, Math.floor(containerWidth - MIN_VIEWER_WIDTH_PX))
    : MAX_TERMINAL_PANEL_WIDTH;
  const upper = Math.min(MAX_TERMINAL_PANEL_WIDTH, maxByContainer);
  return Math.max(MIN_TERMINAL_PANEL_WIDTH, Math.min(upper, numeric));
}

/** Pasa las terminales del workspace entre pestaña del visor y panel lateral derecho. */
export function toggleTerminalPlacement(layout) {
  const cur = sanitizeTerminalLayout(layout);
  if (cur.placement === 'panel') {
    return {
      ...cur,
      placement: 'tab',
      panelOpen: false,
      viewerFocus: 'terminal',
    };
  }
  return {
    ...cur,
    placement: 'panel',
    panelOpen: true,
    viewerFocus: 'file',
  };
}

/**
 * Resuelve qué hace `Ctrl+\`` (o el botón del panel):
 * - Si el panel está abierto y no se fuerza mostrar → lo oculta (las shells siguen vivas).
 * - Si está oculto (o las terminales vivían en pestañas) → muestra el panel lateral y pide abrir una shell si no había ninguna.
 */
export function resolveCtrlBacktickAction(layout, terminalCount = 0, { forceShow = false } = {}) {
  const cur = sanitizeTerminalLayout(layout);
  const count = Math.max(0, Number(terminalCount) || 0);

  if (cur.placement === 'panel' && cur.panelOpen && !forceShow) {
    return {
      nextLayout: { ...cur, panelOpen: false },
      shouldAutoOpen: false,
    };
  }

  return {
    nextLayout: {
      ...cur,
      placement: 'panel',
      panelOpen: true,
      viewerFocus: 'file',
    },
    shouldAutoOpen: count === 0,
  };
}

/**
 * En modo `'tab'`, decide si el cuerpo del visor muestra un archivo o una terminal.
 * Nunca altera ni contamina `viewerStore`: si se cierra la última terminal vuelve a los archivos;
 * si no quedan archivos y hay terminales abiertas, muestra la terminal activa.
 */
export function resolveEffectiveViewerFocus({ placement, viewerFocus, fileTabCount = 0, terminalCount = 0 }) {
  if (placement !== 'tab') return 'file';
  if (viewerFocus === 'terminal' && terminalCount > 0) return 'terminal';
  if (fileTabCount > 0) return 'file';
  if (terminalCount > 0) return 'terminal';
  return 'file';
}
