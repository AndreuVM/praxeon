// Almacén en memoria de las terminales interactivas, uno por workspace (RQ-013, plan §3 y §4 D6).
//
// Vive FUERA de los componentes React (mismo patrón que `viewerStore.js`): al cambiar de vista, de workspace o
// recargar la página, las shells siguen vivas en el servidor y al volver se reengancha a ellas. En `sessionStorage`
// solo se guardan `id`, `shellId`, `title` y la activa — jamás salida, búfer ni secretos.
//
// Todas las dependencias (API del servidor y almacenamiento) se inyectan para probarlo en Vitest sin red ni navegador.

import {
  MAX_TERMINALS_PERSISTED,
  MAX_WORKSPACES,
  STORAGE_KEY,
  addTerminal,
  emptyTerminalState,
  formatTerminalTitle,
  fromServerInfo,
  isValidShellId,
  isValidTerminalId,
  patchTerminal,
  persistable,
  reconcileWithServer,
  removeTerminal,
  renameTerminal,
  replaceTerminal,
  restore,
  sanitizePersisted,
  sanitizeTitle,
  setActiveTerminal,
} from './terminalState.js';

export {
  MAX_TERMINALS_PERSISTED,
  MAX_WORKSPACES,
  STORAGE_KEY,
  addTerminal,
  emptyTerminalState,
  formatTerminalTitle,
  fromServerInfo,
  isValidShellId,
  isValidTerminalId,
  patchTerminal,
  persistable,
  reconcileWithServer,
  removeTerminal,
  renameTerminal,
  replaceTerminal,
  restore,
  sanitizePersisted,
  sanitizeTitle,
  setActiveTerminal,
};

const defaultStorage = () => {
  try {
    return typeof window !== 'undefined' ? window.sessionStorage : null;
  } catch {
    return null;
  }
};

/**
 * Persistencia ligera en `sessionStorage` por workspace (solo ids, shell y título, nunca contenido).
 * Tolerante a JSON corrupto, cuota llena o almacenamiento bloqueado.
 */
export function createTerminalPersistence(storage = defaultStorage()) {
  const read = () => {
    try {
      const parsed = JSON.parse(storage?.getItem(STORAGE_KEY) || 'null');
      if (parsed && typeof parsed === 'object' && parsed.states && typeof parsed.states === 'object' && Array.isArray(parsed.order)) {
        return parsed;
      }
    } catch {
      /* corrupto: empezar de cero */
    }
    return { order: [], states: {} };
  };

  const write = (data) => {
    try {
      storage?.setItem(STORAGE_KEY, JSON.stringify(data));
    } catch {
      /* cuota llena o almacenamiento no disponible */
    }
  };

  return {
    load(workspace) {
      if (!workspace || typeof workspace !== 'string') return emptyTerminalState();
      return sanitizePersisted(read().states[workspace]);
    },
    save(workspace, rawState) {
      if (!workspace || typeof workspace !== 'string') return emptyTerminalState();
      const data = read();
      const clean = persistable(rawState);
      if (clean.terminals.length === 0) {
        delete data.states[workspace];
        data.order = data.order.filter((w) => w !== workspace);
      } else {
        data.states[workspace] = clean;
        data.order = [...data.order.filter((w) => w !== workspace), workspace];
        while (data.order.length > MAX_WORKSPACES) delete data.states[data.order.shift()];
      }
      write(data);
      return clean;
    },
    clear(workspace) {
      if (!workspace || typeof workspace !== 'string') return;
      const data = read();
      delete data.states[workspace];
      data.order = data.order.filter((w) => w !== workspace);
      write(data);
    },
  };
}

export function createTerminalStore({
  list,
  create,
  close,
  load = () => emptyTerminalState(),
  persist = () => {},
}) {
  const states = new Map();        // workspace -> { terminals, active }
  const lastSaved = new Map();     // workspace -> JSON de lo último persistido
  const inflightSync = new Map();  // workspace -> Promise de reconciliación en curso
  const listeners = new Set();
  const EMPTY = emptyTerminalState();

  const emit = () => listeners.forEach((l) => l());
  const get = (ws) => (ws ? states.get(ws) ?? EMPTY : EMPTY);

  const update = (ws, fn) => {
    if (!ws) return;
    const prev = get(ws);
    const next = fn(prev);
    if (next === prev) return;
    states.set(ws, next);
    const serialized = JSON.stringify(persistable(next));
    if (lastSaved.get(ws) !== serialized) {
      lastSaved.set(ws, serialized);
      persist(ws, persistable(next));
    }
    emit();
  };

  /** Hidrata el workspace desde `sessionStorage` sin notificar (seguro durante el primer render). */
  const ensure = (ws) => {
    if (!ws) return EMPTY;
    if (!states.has(ws)) {
      const initial = restore(load(ws));
      states.set(ws, initial);
      lastSaved.set(ws, JSON.stringify(persistable(initial)));
    }
    return get(ws);
  };

  const store = {
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    snapshot: get,
    ensure,

    /**
     * Al volver a la vista o tras una recarga: consulta las terminales vivas del servidor para este workspace,
     * conserva/actualiza las que siguen existiendo y descarta las desaparecidas.
     */
    async activate(ws) {
      if (!ws) return EMPTY;
      ensure(ws);
      if (inflightSync.has(ws)) return inflightSync.get(ws);
      const req = (async () => {
        try {
          const serverList = await list(ws);
          update(ws, (s) => reconcileWithServer(s, serverList));
        } catch (err) {
          // 403 (función apagada o cliente remoto): descartar las que estaban «en espera» sin dejarlas colgadas
          if (err?.status === 403) {
            update(ws, (s) => reconcileWithServer(s, []));
          }
          // Fallo transitorio de red: se conserva el estado actual hasta que vuelva el servidor
        } finally {
          if (inflightSync.get(ws) === req) inflightSync.delete(ws);
        }
        return get(ws);
      })();
      inflightSync.set(ws, req);
      return req;
    },

    /** Abre una nueva terminal en el servidor y la añade como activa en `ws`. */
    async open(ws, { shellId = null, cwd = '', cols = 80, rows = 24, title = null } = {}) {
      if (!ws) throw new Error('Workspace requerido para abrir una terminal.');
      ensure(ws);
      const info = await create({ workspace: ws, cwd: cwd || undefined, shellId: shellId || undefined, cols, rows });
      const existing = get(ws).terminals;
      const entry = fromServerInfo(info, null);
      if (!entry) throw new Error('El servidor devolvió una terminal no válida.');
      entry.title = title ? sanitizeTitle(title, entry.shellLabel) : formatTerminalTitle(entry.shellLabel, entry.shellId, entry.cwd, existing);
      update(ws, (s) => addTerminal(s, entry));
      return entry;
    },

    select: (ws, id) => update(ws, (s) => setActiveTerminal(s, id)),
    patch: (ws, id, changes) => update(ws, (s) => patchTerminal(s, id, changes)),
    rename: (ws, id, title) => update(ws, (s) => renameTerminal(s, id, title)),
    markExited: (ws, id, exitCode) => update(ws, (s) => patchTerminal(s, id, { status: 'exited', exitCode: exitCode ?? null })),
    markGone: (ws, id) => update(ws, (s) => removeTerminal(s, id)),

    /** Cierra la terminal en el servidor y la quita del workspace. Ignora 404 si ya no existía. */
    async close(ws, id) {
      if (!ws || !id) return;
      ensure(ws);
      update(ws, (s) => removeTerminal(s, id));
      try {
        await close(id);
      } catch (err) {
        if (err?.status !== 404 && err?.code !== 'terminal_not_found') throw err;
      }
    },

    /**
     * Reinicia una terminal (normalmente tras «proceso terminado»): limpia la anterior si seguía retenida,
     * crea una nueva con la misma shell y carpeta inicial, y la sustituye en la misma posición.
     */
    async restart(ws, id, { cols, rows } = {}) {
      if (!ws || !id) return null;
      ensure(ws);
      const prev = get(ws).terminals.find((t) => t.id === id);
      if (!prev) return null;

      try {
        await close(id);
      } catch (err) {
        if (err?.status !== 404 && err?.code !== 'terminal_not_found') {
          // No bloquear el reinicio si la terminal ya estaba terminada y el cierre devolvió otro error
        }
      }

      const info = await create({
        workspace: ws,
        cwd: prev.cwd || undefined,
        shellId: prev.shellId || undefined,
        cols: cols ?? prev.cols ?? 80,
        rows: rows ?? prev.rows ?? 24,
      });
      const next = fromServerInfo(info, prev);
      if (!next) throw new Error('El servidor devolvió una terminal no válida al reiniciar.');
      update(ws, (s) => replaceTerminal(s, id, next));
      return next;
    },
  };

  return store;
}
