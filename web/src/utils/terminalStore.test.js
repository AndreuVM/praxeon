import { describe, expect, it } from 'vitest';
import {
  MAX_TERMINALS_PERSISTED,
  MAX_WORKSPACES,
  STORAGE_KEY,
  addTerminal,
  createTerminalPersistence,
  createTerminalStore,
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
} from './terminalStore.js';

const memoryStorage = (initial = {}) => {
  const data = { ...initial };
  return {
    data,
    getItem: (k) => (k in data ? data[k] : null),
    setItem: (k, v) => {
      data[k] = String(v);
    },
  };
};

const serverInfo = (id, overrides = {}) => ({
  id,
  workspace: '/ws/demo',
  cwd: '',
  shell: 'pwsh',
  shell_label: 'PowerShell 7',
  pid: 4200,
  cols: 80,
  rows: 24,
  status: 'running',
  exit_code: null,
  created_at: 1700000000,
  exited_at: null,
  ...overrides,
});

const entry = (id, overrides = {}) => ({
  id,
  shellId: 'pwsh',
  shellLabel: 'PowerShell 7',
  title: 'PowerShell 7',
  cwd: '',
  status: 'running',
  exitCode: null,
  cols: 80,
  rows: 24,
  pid: 4200,
  error: null,
  ...overrides,
});

describe('terminalState: validadores y títulos', () => {
  it('valida ids de terminal y de shell', () => {
    expect(isValidTerminalId('term_abc123-_Z')).toBe(true);
    for (const bad of ['', '   ', '../x', 'a/b', 'id con espacios', '<script>', null, 42, 'x'.repeat(129)]) {
      expect(isValidTerminalId(bad)).toBe(false);
    }
    expect(isValidShellId('pwsh')).toBe(true);
    expect(isValidShellId('git-bash')).toBe(true);
    for (const bad of ['', '/bin/sh', 'cmd /c', 'a'.repeat(33), null]) {
      expect(isValidShellId(bad)).toBe(false);
    }
  });

  it('sanea títulos eliminando caracteres de control y acotando longitud', () => {
    expect(sanitizeTitle('  PowerShell\x00\x1b 7 \n ')).toBe('PowerShell 7');
    expect(sanitizeTitle('   ', 'CMD')).toBe('CMD');
    expect(sanitizeTitle(null, 'CMD')).toBe('CMD');
    expect(sanitizeTitle('x'.repeat(120)).length).toBe(80);
  });

  it('formatTerminalTitle incluye carpeta si hay cwd y evita duplicados', () => {
    expect(formatTerminalTitle('PowerShell 7', 'pwsh', '', [])).toBe('PowerShell 7');
    expect(formatTerminalTitle('PowerShell 7', 'pwsh', 'src/api', [])).toBe('PowerShell 7 · api');
    const existing = [entry('t1', { title: 'PowerShell 7' }), entry('t2', { title: 'PowerShell 7 (2)' })];
    expect(formatTerminalTitle('PowerShell 7', 'pwsh', '', existing)).toBe('PowerShell 7 (3)');
  });
});

describe('terminalState: saneado y persistencia', () => {
  it('persistable solo conserva id, shellId, title y active — nunca salida ni secretos', () => {
    const state = {
      terminals: [
        {
          ...entry('term_1', { title: 'Mi shell' }),
          output: 'SECRETO-DE-SALIDA',
          buffer: 'MAS-SECRETOS',
          content: 'TEXTO-TECLEADO',
          error: 'un error',
          pid: 9999,
        },
      ],
      active: 'term_1',
    };
    const saved = persistable(state);
    expect(saved).toEqual({
      terminals: [{ id: 'term_1', shellId: 'pwsh', title: 'Mi shell' }],
      active: 'term_1',
    });
    const raw = JSON.stringify(saved);
    expect(raw).not.toContain('SECRETO');
    expect(raw).not.toContain('TEXTO-TECLEADO');
    expect(raw).not.toContain('9999');
  });

  it('sanitizePersisted descarta entradas corruptas, duplicadas, campos extra y respeta el tope', () => {
    const many = Array.from({ length: MAX_TERMINALS_PERSISTED + 4 }, (_, i) => ({
      id: `term_${i}`,
      shellId: 'bash',
      title: `Bash ${i}`,
      output: 'NO-DEBE-QUEDAR',
    }));
    const raw = {
      terminals: [
        null,
        'basura',
        { id: '../escape', shellId: 'bash', title: 'malo' },
        { id: 'term_ok', shellId: '/bin/sh', title: 'shell mala' },
        { id: 'term_0', shellId: 'bash', title: 'duplicada antes' },
        ...many,
      ],
      active: 'term_0', // quedará fuera por el tope
    };
    const clean = sanitizePersisted(raw);
    expect(clean.terminals).toHaveLength(MAX_TERMINALS_PERSISTED);
    expect(clean.terminals[0].id).toBe('term_4');
    expect(clean.terminals.at(-1).id).toBe(`term_${MAX_TERMINALS_PERSISTED + 3}`);
    expect(clean.active).toBeNull();
    expect(JSON.stringify(clean)).not.toContain('NO-DEBE-QUEDAR');
    expect(Object.keys(clean.terminals[0]).sort()).toEqual(['id', 'shellId', 'title']);
  });

  it('restore hidrata en estado connecting y tolera basura', () => {
    for (const junk of [null, undefined, 123, 'x', {}, { terminals: 'nope' }]) {
      expect(restore(junk)).toEqual(emptyTerminalState());
    }
    const r = restore({
      terminals: [
        { id: 'term_a', shellId: 'pwsh', title: 'PS' },
        { id: 'term_b', shellId: 'cmd', title: 'CMD' },
      ],
      active: 'term_a',
    });
    expect(r.active).toBe('term_a');
    expect(r.terminals.map((t) => [t.id, t.shellId, t.title, t.status, t.exitCode])).toEqual([
      ['term_a', 'pwsh', 'PS', 'connecting', null],
      ['term_b', 'cmd', 'CMD', 'connecting', null],
    ]);

    const fallback = restore({ terminals: [{ id: 'term_a', shellId: 'pwsh', title: 'PS' }], active: 'missing' });
    expect(fallback.active).toBe('term_a');
  });
});

describe('terminalState: operaciones de lista y reconciliación', () => {
  it('addTerminal, setActiveTerminal, patchTerminal, renameTerminal y removeTerminal', () => {
    let s = emptyTerminalState();
    s = addTerminal(s, entry('t1', { title: 'Uno' }));
    s = addTerminal(s, entry('t2', { title: 'Dos' }));
    s = addTerminal(s, entry('t3', { title: 'Tres' }));
    expect(s.active).toBe('t3');

    expect(setActiveTerminal(s, 'inexistente')).toBe(s);
    s = setActiveTerminal(s, 't2');
    expect(s.active).toBe('t2');
    expect(setActiveTerminal(s, 't2')).toBe(s);

    expect(patchTerminal(s, 't2', { status: 'running' })).toBe(s);
    expect(patchTerminal(s, 'inexistente', { status: 'exited' })).toBe(s);
    s = patchTerminal(s, 't2', { status: 'exited', exitCode: 1 });
    expect(s.terminals[1]).toMatchObject({ status: 'exited', exitCode: 1 });

    s = renameTerminal(s, 't2', '  Build \n');
    expect(s.terminals[1].title).toBe('Build');

    // Al cerrar la activa ('t2', índice 1), pasa a la vecina en ese índice ('t3')
    s = removeTerminal(s, 't2');
    expect(s.terminals.map((t) => t.id)).toEqual(['t1', 't3']);
    expect(s.active).toBe('t3');

    // Cerrar la última activa pasa a 't1'; cerrar la única deja null
    s = removeTerminal(s, 't3');
    expect(s.active).toBe('t1');
    s = removeTerminal(s, 't1');
    expect(s).toEqual(emptyTerminalState());
    expect(removeTerminal(s, 't1')).toBe(s);
  });

  it('replaceTerminal sustituye en el mismo sitio y actualiza active si correspondía', () => {
    const s = { terminals: [entry('t1'), entry('t2', { status: 'exited', exitCode: 2 }), entry('t3')], active: 't2' };
    const next = replaceTerminal(s, 't2', entry('t2_new', { title: 'PowerShell 7' }));
    expect(next.terminals.map((t) => t.id)).toEqual(['t1', 't2_new', 't3']);
    expect(next.active).toBe('t2_new');

    const keepActive = replaceTerminal({ ...s, active: 't1' }, 't2', entry('t2_new'));
    expect(keepActive.active).toBe('t1');
  });

  it('reconcileWithServer reengancha las vivas/retenidas, descarta las desaparecidas e incorpora nuevas vivas', () => {
    const local = restore({
      terminals: [
        { id: 't_dead', shellId: 'cmd', title: 'Muerta' },
        { id: 't_alive', shellId: 'pwsh', title: 'Mi servidor dev' },
        { id: 't_exited', shellId: 'bash', title: 'Tests' },
      ],
      active: 't_dead',
    });

    const reconciled = reconcileWithServer(local, [
      serverInfo('t_alive', { shell: 'pwsh', shell_label: 'PowerShell 7', cwd: 'web', pid: 111 }),
      serverInfo('t_exited', { shell: 'bash', shell_label: 'bash', status: 'exited', exit_code: 7 }),
      serverInfo('t_extra', { shell: 'cmd', shell_label: 'CMD', status: 'running' }),
      serverInfo('t_extra_exited', { shell: 'cmd', shell_label: 'CMD', status: 'exited', exit_code: 0 }),
    ]);

    expect(reconciled.terminals.map((t) => t.id)).toEqual(['t_alive', 't_exited', 't_extra']);
    expect(reconciled.terminals[0]).toMatchObject({ title: 'Mi servidor dev', cwd: 'web', status: 'running', pid: 111 });
    expect(reconciled.terminals[1]).toMatchObject({ title: 'Tests', status: 'exited', exitCode: 7 });
    expect(reconciled.terminals[2]).toMatchObject({ shellId: 'cmd', status: 'running' });
    // 't_dead' desapareció → pasa a la última viva
    expect(reconciled.active).toBe('t_extra');

    // Reconciliar de nuevo con la misma lista devuelve exactamente la misma referencia
    expect(reconcileWithServer(reconciled, [
      serverInfo('t_alive', { shell: 'pwsh', shell_label: 'PowerShell 7', cwd: 'web', pid: 111 }),
      serverInfo('t_exited', { shell: 'bash', shell_label: 'bash', status: 'exited', exit_code: 7 }),
      serverInfo('t_extra', { shell: 'cmd', shell_label: 'CMD', status: 'running' }),
    ])).toBe(reconciled);
  });

  it('fromServerInfo ignora respuestas inválidas', () => {
    expect(fromServerInfo(null)).toBeNull();
    expect(fromServerInfo({ id: '../bad' })).toBeNull();
  });
});

describe('createTerminalPersistence', () => {
  it('aisla workspaces, tolera JSON corrupto/errores de cuota y aplica LRU', () => {
    const storage = memoryStorage();
    const p = createTerminalPersistence(storage);
    p.save('/ws/A', { terminals: [entry('t1', { title: 'A1' })], active: 't1' });
    p.save('/ws/B', { terminals: [entry('t2', { title: 'B1', shellId: 'cmd' })], active: 't2' });

    expect(p.load('/ws/A')).toEqual({ terminals: [{ id: 't1', shellId: 'pwsh', title: 'A1' }], active: 't1' });
    expect(p.load('/ws/B')).toEqual({ terminals: [{ id: 't2', shellId: 'cmd', title: 'B1' }], active: 't2' });
    expect(p.load('/ws/C')).toEqual(emptyTerminalState());

    // Al vaciar un workspace, se limpia del storage
    p.save('/ws/A', emptyTerminalState());
    expect(p.load('/ws/A')).toEqual(emptyTerminalState());

    // JSON corrupto
    const corrupt = createTerminalPersistence(memoryStorage({ [STORAGE_KEY]: '{rotisimo' }));
    expect(corrupt.load('/ws/A')).toEqual(emptyTerminalState());

    // Cuota llena o storage ausente no lanzan
    const throwing = { getItem: () => null, setItem: () => { throw new Error('QuotaExceededError'); } };
    expect(() => createTerminalPersistence(throwing).save('/ws/A', { terminals: [entry('t1')], active: 't1' })).not.toThrow();
    expect(() => createTerminalPersistence(null).load('/ws/A')).not.toThrow();

    // Límite LRU de workspaces
    const lruStorage = memoryStorage();
    const lru = createTerminalPersistence(lruStorage);
    for (let i = 0; i < MAX_WORKSPACES + 2; i += 1) {
      lru.save(`/w${i}`, { terminals: [entry(`t_${i}`)], active: `t_${i}` });
    }
    expect(lru.load('/w0')).toEqual(emptyTerminalState());
    expect(lru.load('/w1')).toEqual(emptyTerminalState());
    expect(lru.load(`/w${MAX_WORKSPACES + 1}`).terminals).toHaveLength(1);
  });
});

describe('createTerminalStore: ciclo completo, recarga y cambio de workspace', () => {
  const makeHarness = ({ storage = memoryStorage() } = {}) => {
    const server = new Map(); // id -> TerminalInfo
    let seq = 0;
    const calls = { list: [], create: [], close: [] };
    const persistence = createTerminalPersistence(storage);

    const store = createTerminalStore({
      list: async (ws) => {
        calls.list.push(ws);
        return [...server.values()].filter((info) => info.workspace === ws);
      },
      create: async ({ workspace, cwd, shellId, cols, rows }) => {
        calls.create.push({ workspace, cwd, shellId, cols, rows });
        const id = `term_${++seq}`;
        const info = serverInfo(id, {
          workspace,
          cwd: cwd || '',
          shell: shellId || 'pwsh',
          shell_label: shellId === 'cmd' ? 'CMD' : 'PowerShell 7',
          cols: cols || 80,
          rows: rows || 24,
        });
        server.set(id, info);
        return info;
      },
      close: async (id) => {
        calls.close.push(id);
        if (!server.has(id)) {
          throw Object.assign(new Error('No existe'), { status: 404, code: 'terminal_not_found' });
        }
        const info = server.get(id);
        server.delete(id);
        return info;
      },
      load: (ws) => persistence.load(ws),
      persist: (ws, state) => persistence.save(ws, state),
    });

    return { store, server, calls, storage, persistence };
  };

  it('separa terminales entre workspaces y conserva estado al cambiar y volver', async () => {
    const { store } = makeHarness();
    const a1 = await store.open('/ws/A', { shellId: 'pwsh' });
    const b1 = await store.open('/ws/B', { shellId: 'cmd', cwd: 'sub' });
    store.rename('/ws/A', a1.id, 'Dev server');

    expect(store.snapshot('/ws/A').terminals.map((t) => [t.id, t.title])).toEqual([[a1.id, 'Dev server']]);
    expect(store.snapshot('/ws/B').terminals.map((t) => [t.id, t.shellId, t.cwd])).toEqual([[b1.id, 'cmd', 'sub']]);

    await store.activate('/ws/A');
    expect(store.snapshot('/ws/A').terminals[0].title).toBe('Dev server');
    expect(store.snapshot('/ws/B').active).toBe(b1.id);
  });

  it('tras una recarga se reengancha a las terminales vivas en el servidor y descarta las desaparecidas', async () => {
    const storage = memoryStorage();
    const first = makeHarness({ storage });
    const t1 = await first.store.open('/ws/A', { shellId: 'pwsh' });
    const t2 = await first.store.open('/ws/A', { shellId: 'cmd' });
    first.store.rename('/ws/A', t1.id, 'API local');
    first.store.select('/ws/A', t1.id);

    // Simular recarga: nuevo almacén en memoria sobre el mismo sessionStorage, pero t2 ya murió en el servidor
    const persistence = createTerminalPersistence(storage);
    const second = createTerminalStore({
      list: async (ws) => [...first.server.values()].filter((i) => i.workspace === ws && i.id !== t2.id),
      create: async () => { throw new Error('unused'); },
      close: async () => ({}),
      load: (ws) => persistence.load(ws),
      persist: (ws, state) => persistence.save(ws, state),
    });

    second.ensure('/ws/A');
    expect(second.snapshot('/ws/A').terminals.map((t) => [t.id, t.status])).toEqual([
      [t1.id, 'connecting'],
      [t2.id, 'connecting'],
    ]);

    await second.activate('/ws/A');
    expect(second.snapshot('/ws/A').terminals.map((t) => [t.id, t.title, t.status])).toEqual([
      [t1.id, 'API local', 'running'],
    ]);
    expect(second.snapshot('/ws/A').active).toBe(t1.id);
    // sessionStorage ya no recuerda t2
    expect(persistence.load('/ws/A').terminals.map((t) => t.id)).toEqual([t1.id]);
  });

  it('close elimina del estado, llama DELETE al servidor e ignora 404 si ya no existía', async () => {
    const { store, server, calls } = makeHarness();
    const t1 = await store.open('/ws/A', { shellId: 'pwsh' });
    const t2 = await store.open('/ws/A', { shellId: 'cmd' });

    await store.close('/ws/A', t1.id);
    expect(calls.close).toEqual([t1.id]);
    expect(server.has(t1.id)).toBe(false);
    expect(store.snapshot('/ws/A').terminals.map((t) => t.id)).toEqual([t2.id]);

    // Si t2 ya desapareció en el servidor, close no lanza error
    server.delete(t2.id);
    await expect(store.close('/ws/A', t2.id)).resolves.toBeUndefined();
    expect(store.snapshot('/ws/A')).toEqual(emptyTerminalState());
  });

  it('restart relanza con la misma shell, carpeta y título en la misma posición', async () => {
    const { store, calls } = makeHarness();
    const t1 = await store.open('/ws/A', { shellId: 'pwsh', cwd: 'web' });
    const t2 = await store.open('/ws/A', { shellId: 'cmd' });
    store.rename('/ws/A', t1.id, 'Vite');
    store.select('/ws/A', t1.id);
    store.markExited('/ws/A', t1.id, 130);

    const restarted = await store.restart('/ws/A', t1.id, { cols: 120, rows: 35 });
    expect(restarted.id).not.toBe(t1.id);
    expect(calls.create.at(-1)).toEqual({
      workspace: '/ws/A',
      cwd: 'web',
      shellId: 'pwsh',
      cols: 120,
      rows: 35,
    });
    const snap = store.snapshot('/ws/A');
    expect(snap.terminals.map((t) => t.id)).toEqual([restarted.id, t2.id]);
    expect(snap.terminals[0]).toMatchObject({ title: 'Vite', status: 'running', exitCode: null, cwd: 'web' });
    expect(snap.active).toBe(restarted.id);
  });

  it('activate en 403 limpia terminales pendientes y en error transitorio conserva el estado', async () => {
    const storage = memoryStorage();
    const persistence = createTerminalPersistence(storage);
    persistence.save('/ws/A', { terminals: [entry('t1')], active: 't1' });

    let mode = 'offline';
    const store = createTerminalStore({
      list: async () => {
        if (mode === 'offline') throw Object.assign(new Error('Sin red'), { status: 0 });
        throw Object.assign(new Error('Desactivada'), { status: 403, code: 'terminal_disabled' });
      },
      create: async () => { throw new Error('unused'); },
      close: async () => ({}),
      load: (ws) => persistence.load(ws),
      persist: (ws, state) => persistence.save(ws, state),
    });

    await store.activate('/ws/A');
    expect(store.snapshot('/ws/A').terminals).toHaveLength(1);

    mode = 'forbidden';
    await store.activate('/ws/A');
    expect(store.snapshot('/ws/A')).toEqual(emptyTerminalState());
  });
});
