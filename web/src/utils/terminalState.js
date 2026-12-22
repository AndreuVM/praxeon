// Estado puro de las terminales por workspace (RQ-013, plan §3 y §4 D6).
//
// Cada función recibe `{ terminals, active }` y devuelve un objeto nuevo (o el MISMO si nada cambia, para evitar
// repintados innecesarios en React).
//
// En memoria cada terminal tiene `{ id, shellId, shellLabel, title, cwd, status, exitCode, cols, rows, pid, error }`.
// En `sessionStorage` solo se persiste `{ terminals: [{ id, shellId, title }], active }`: NUNCA contenido, búfer ni secretos.

export const STORAGE_KEY = 'praxeon:terminal:v1';
export const MAX_TERMINALS_PERSISTED = 20;
export const MAX_WORKSPACES = 20;

const MAX_ID_LENGTH = 128;
const MAX_SHELL_ID_LENGTH = 32;
const MAX_TITLE_LENGTH = 80;
const VALID_ID = /^[A-Za-z0-9_-]+$/;
const VALID_SHELL_ID = /^[A-Za-z0-9_-]+$/;

function stripControlChars(text) {
  let out = '';
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    if (code > 0x1f && code !== 0x7f) out += text[i];
  }
  return out;
}

export const emptyTerminalState = () => ({ terminals: [], active: null });

export function isValidTerminalId(id) {
  return typeof id === 'string' && id.length > 0 && id.length <= MAX_ID_LENGTH && VALID_ID.test(id);
}

export function isValidShellId(shellId) {
  return typeof shellId === 'string' && shellId.length > 0 && shellId.length <= MAX_SHELL_ID_LENGTH && VALID_SHELL_ID.test(shellId);
}

export function sanitizeTitle(title, fallback = 'Terminal') {
  if (typeof title !== 'string') return fallback;
  const clean = stripControlChars(title).trim().slice(0, MAX_TITLE_LENGTH);
  return clean || fallback;
}

const lastId = (terminals) => (terminals.length ? terminals[terminals.length - 1].id : null);

/** Construye un título legible y único dentro del workspace (p. ej. «PowerShell 7» o «PowerShell 7 · src (2)»). */
export function formatTerminalTitle(shellLabel, shellId, cwd = '', existingTerminals = []) {
  const baseLabel = sanitizeTitle(shellLabel || shellId || 'Terminal', 'Terminal');
  const folder = typeof cwd === 'string' && cwd.trim() ? cwd.trim().split('/').filter(Boolean).pop() : '';
  const base = sanitizeTitle(folder ? `${baseLabel} · ${folder}` : baseLabel, baseLabel);
  const used = new Set((existingTerminals || []).map((t) => t.title));
  if (!used.has(base)) return base;
  for (let n = 2; n < 1000; n += 1) {
    const candidate = sanitizeTitle(`${base} (${n})`, base);
    if (!used.has(candidate)) return candidate;
  }
  return base;
}

/** Normaliza la respuesta `TerminalInfo` del servidor al modelo del almacén, conservando el título previo si existía. */
export function fromServerInfo(info, existing = null) {
  if (!info || typeof info !== 'object' || !isValidTerminalId(info.id)) return null;
  const shellId = isValidShellId(info.shell) ? info.shell : (existing?.shellId || 'shell');
  const shellLabel = sanitizeTitle(info.shell_label || existing?.shellLabel || shellId, shellId);
  const cwd = typeof info.cwd === 'string' ? info.cwd : (existing?.cwd || '');
  const status = info.status === 'exited' ? 'exited' : 'running';
  const exitCode = status === 'exited' && typeof info.exit_code === 'number' ? info.exit_code : null;
  const title = existing?.title ? sanitizeTitle(existing.title, shellLabel) : formatTerminalTitle(shellLabel, shellId, cwd);

  return {
    id: info.id,
    shellId,
    shellLabel,
    title,
    cwd,
    status,
    exitCode,
    cols: Number.isInteger(info.cols) && info.cols > 0 ? info.cols : (existing?.cols ?? 80),
    rows: Number.isInteger(info.rows) && info.rows > 0 ? info.rows : (existing?.rows ?? 24),
    pid: Number.isInteger(info.pid) ? info.pid : (existing?.pid ?? null),
    error: null,
  };
}

/**
 * Sanea lo leído del almacenamiento (`sessionStorage`): descarta entradas malformadas, ids/shells inválidos,
 * duplicados y CUALQUIER campo extra (como salida o contenido). Respeta el tope `MAX_TERMINALS_PERSISTED`.
 */
export function sanitizePersisted(raw) {
  const out = emptyTerminalState();
  if (!raw || typeof raw !== 'object' || !Array.isArray(raw.terminals)) return out;
  const seen = new Set();
  for (const item of raw.terminals) {
    if (!item || typeof item !== 'object') continue;
    if (!isValidTerminalId(item.id) || seen.has(item.id)) continue;
    if (!isValidShellId(item.shellId)) continue;
    seen.add(item.id);
    out.terminals.push({
      id: item.id,
      shellId: item.shellId,
      title: sanitizeTitle(item.title, item.shellId),
    });
  }
  out.terminals = out.terminals.slice(-MAX_TERMINALS_PERSISTED);
  if (isValidTerminalId(raw.active) && out.terminals.some((t) => t.id === raw.active)) {
    out.active = raw.active;
  }
  return out;
}

/** Lo único que se escribe en `sessionStorage`: id, shellId, title y la activa. Jamás contenido ni salida. */
export function persistable(state) {
  const terminals = (Array.isArray(state?.terminals) ? state.terminals : [])
    .filter((t) => isValidTerminalId(t?.id) && isValidShellId(t?.shellId))
    .slice(-MAX_TERMINALS_PERSISTED)
    .map((t) => ({
      id: t.id,
      shellId: t.shellId,
      title: sanitizeTitle(t.title, t.shellId),
    }));
  const active = isValidTerminalId(state?.active) && terminals.some((t) => t.id === state.active) ? state.active : null;
  return { terminals, active };
}

/** Estado inicial en memoria a partir de lo recordado (pendiente de comprobar con el servidor). */
export function restore(saved) {
  const clean = sanitizePersisted(saved);
  const terminals = clean.terminals.map((t) => ({
    id: t.id,
    shellId: t.shellId,
    shellLabel: t.shellId,
    title: t.title,
    cwd: '',
    status: 'connecting',
    exitCode: null,
    cols: 80,
    rows: 24,
    pid: null,
    error: null,
  }));
  const active = clean.active && terminals.some((t) => t.id === clean.active) ? clean.active : lastId(terminals);
  return { terminals, active };
}

/** Añade una terminal (o actualiza si ya existía ese id) y la activa. */
export function addTerminal(state, entry) {
  if (!entry || !isValidTerminalId(entry.id)) return state;
  const idx = state.terminals.findIndex((t) => t.id === entry.id);
  if (idx !== -1) {
    const updated = state.terminals.map((t, i) => (i === idx ? { ...t, ...entry } : t));
    return { terminals: updated, active: entry.id };
  }
  return { terminals: [...state.terminals, entry], active: entry.id };
}

/** Sustituye una terminal (p. ej. al pulsar «Reiniciar») conservando su posición en la lista. */
export function replaceTerminal(state, oldId, nextEntry) {
  if (!nextEntry || !isValidTerminalId(nextEntry.id)) return state;
  const idx = state.terminals.findIndex((t) => t.id === oldId);
  if (idx === -1) return addTerminal(state, nextEntry);
  const terminals = state.terminals
    .filter((t, i) => i === idx || t.id !== nextEntry.id)
    .map((t) => (t.id === oldId ? nextEntry : t));
  const active = state.active === oldId ? nextEntry.id : state.active;
  return { terminals, active };
}

export function setActiveTerminal(state, id) {
  if (state.active === id || !state.terminals.some((t) => t.id === id)) return state;
  return { ...state, active: id };
}

/** Actualiza campos de una terminal existente. Si ya se cerró, no la resucita. */
export function patchTerminal(state, id, changes) {
  const term = state.terminals.find((t) => t.id === id);
  if (!term || !changes || typeof changes !== 'object') return state;
  const keys = Object.keys(changes);
  if (!keys.length || keys.every((k) => Object.is(term[k], changes[k]))) return state;
  return {
    ...state,
    terminals: state.terminals.map((t) => (t === term ? { ...t, ...changes } : t)),
  };
}

export function renameTerminal(state, id, title) {
  const term = state.terminals.find((t) => t.id === id);
  if (!term) return state;
  const clean = sanitizeTitle(title, term.shellLabel || term.shellId);
  if (term.title === clean) return state;
  return patchTerminal(state, id, { title: clean });
}

/** Elimina una terminal de la lista; si era la activa, activa la vecina o `null`. */
export function removeTerminal(state, id) {
  const idx = state.terminals.findIndex((t) => t.id === id);
  if (idx === -1) return state;
  const terminals = state.terminals.filter((t) => t.id !== id);
  let active = state.active;
  if (active === id) {
    active = terminals.length ? terminals[Math.min(idx, terminals.length - 1)].id : null;
  }
  return { terminals, active };
}

function sameTerminalEntry(a, b) {
  return (
    a.id === b.id &&
    a.shellId === b.shellId &&
    a.shellLabel === b.shellLabel &&
    a.title === b.title &&
    a.cwd === b.cwd &&
    a.status === b.status &&
    a.exitCode === b.exitCode &&
    a.cols === b.cols &&
    a.rows === b.rows &&
    a.pid === b.pid &&
    a.error === b.error
  );
}

/**
 * Reconcilia el estado local (restaurado o en memoria) con las terminales que existen realmente en el servidor:
 * - Las que siguen vivas (o terminadas aún retenidas) en el servidor se conservan y actualizan.
 * - Las que ya no existen en el servidor se descartan.
 * - Las terminales vivas del servidor para este workspace que no estaban en la lista local se incorporan para poder reengancharse.
 */
export function reconcileWithServer(state, serverInfos) {
  const list = Array.isArray(serverInfos) ? serverInfos : [];
  const byId = new Map();
  for (const info of list) {
    if (info && isValidTerminalId(info.id)) byId.set(info.id, info);
  }

  const next = [];
  const included = new Set();

  for (const local of state.terminals) {
    const live = byId.get(local.id);
    if (!live) continue; // ya no existe en el servidor: se descarta
    const merged = fromServerInfo(live, local);
    if (merged) {
      next.push(merged);
      included.add(merged.id);
    }
  }

  // Terminales activas en el servidor que no constaban en sessionStorage (p. ej. tras limpiar storage o desde otra pestaña)
  for (const info of list) {
    if (!info || !isValidTerminalId(info.id) || included.has(info.id)) continue;
    if (info.status === 'exited') continue;
    const entry = fromServerInfo(info, null);
    if (entry) {
      entry.title = formatTerminalTitle(entry.shellLabel, entry.shellId, entry.cwd, next);
      next.push(entry);
      included.add(entry.id);
    }
  }

  const active = state.active && next.some((t) => t.id === state.active) ? state.active : lastId(next);
  if (
    active === state.active &&
    next.length === state.terminals.length &&
    next.every((t, i) => sameTerminalEntry(t, state.terminals[i]))
  ) {
    return state;
  }
  return { terminals: next, active };
}
