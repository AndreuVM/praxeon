// Pruebas de AgentSession (FE-007) con una API y un WebSocket falsos: ciclo de vida del socket, aislamiento entre sesiones y acciones.
import { readFileSync } from 'node:fs';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentSession, createSessionRegistry } from './agentSession.js';
import { createChatRegistry } from '../utils/chatStore.js';

const fixtures = JSON.parse(readFileSync(new URL('../utils/__fixtures__/sessionStreams.json', import.meta.url), 'utf8'));
const golden = JSON.parse(readFileSync(new URL('../utils/__fixtures__/sessionGolden.json', import.meta.url), 'utf8'));
const MANUAL = fixtures.find((f) => f.name === 'manual_actions_restricted');

function makeEnv(overrides = {}) {
  const streams = [];
  const api = {
    createWebSocketStream: vi.fn((sid, onMessage, onStatus, getSeq) => {
      const s = { sid, onMessage, onStatus, getSeq, closed: false, close: vi.fn(() => { s.closed = true; }) };
      streams.push(s);
      return s;
    }),
    runMission: vi.fn(async (cfg) => ({ data: { session_id: 'run-1', chat_id: cfg.chat_id || null, execution_mode: cfg.execution_mode } })),
    releaseChatCli: vi.fn(async (chatId) => ({ data: { chat_id: chatId, evicted: true } })),
    pauseMission: vi.fn(async () => ({})),
    resumeMission: vi.fn(async () => ({})),
    stopMission: vi.fn(async () => ({})),
    confirmDecision: vi.fn(async () => ({})),
    rejectDecision: vi.fn(async () => ({})),
    executeDecision: vi.fn(async () => ({ data: { success: true, execution_time_ms: 5, output: 'hecho' } })),
    fetchSession: vi.fn(async () => null),
    fetchSessionDecisions: vi.fn(async () => ({ data: [] })),
    fetchAllEvents: vi.fn(async () => []),
    fetchDecisionDetail: vi.fn(async () => null),
    ...overrides.api,
  };
  let sessionsList = [];
  const persisted = vi.fn();
  const env = {
    streams,
    api,
    persisted,
    notify: vi.fn(),
    ui: { showLive: vi.fn(), closeDrawer: vi.fn(), openStep: vi.fn() },
    get sessionsList() { return sessionsList; },
  };
  env.deps = {
    api,
    notify: env.notify,
    chats: createChatRegistry({ load: () => ({}), persist: persisted, delayMs: 10 }),
    rebuildChat: vi.fn(() => []),
    buildCascade: () => ({ provider: 'cascade' }),
    getSessionsList: () => sessionsList,
    setSessionsList: (v) => { sessionsList = typeof v === 'function' ? v(sessionsList) : v; },
    onRuntimeActive: vi.fn(),
    ui: env.ui,
    ...overrides.deps,
  };
  return env;
}

const seed = (store, sid = 'rec-fixture', extra = {}) => store.setSession({ ...MANUAL.initial.session, sessionId: sid, ...extra });
const pushAll = (stream, events) => events.forEach((ev) => stream.onMessage({ action: 'event', data: structuredClone(ev) }));
const asJson = (o) => JSON.parse(JSON.stringify(o));

beforeEach(() => { vi.useFakeTimers(); });
afterEach(() => { vi.useRealTimers(); });

describe('WebSocket por sesión', () => {
  it('no abre nada con la sesión «ready» y abre uno al fijar un id real', () => {
    const env = makeEnv();
    const store = new AgentSession(env.deps);
    expect(env.streams).toHaveLength(0);
    seed(store);
    expect(env.streams).toHaveLength(1);
    expect(env.streams[0].sid).toBe('rec-fixture');
  });

  it('cambiar de sesión cierra el socket anterior y abre el nuevo; el mismo id no reabre', () => {
    const env = makeEnv();
    const store = new AgentSession(env.deps);
    seed(store, 'a');
    seed(store, 'a', { status: 'otra cosa' });
    expect(env.streams).toHaveLength(1);
    seed(store, 'b');
    expect(env.streams[0].closed).toBe(true);
    expect(env.streams.map((s) => s.sid)).toEqual(['a', 'b']);
    expect(env.streams[1].closed).toBe(false);
  });

  it('dispose cierra el socket y deja de aceptar eventos; activate lo recupera', () => {
    const env = makeEnv();
    const store = new AgentSession(env.deps);
    seed(store, 'a');
    const first = env.streams[0];
    store.dispose();
    expect(first.closed).toBe(true);
    pushAll(first, MANUAL.events.slice(0, 3));
    expect(store.getState().events).toHaveLength(0);
    store.activate();
    expect(env.streams).toHaveLength(2);
    expect(env.streams[1].sid).toBe('a');
    expect(env.streams[1].closed).toBe(false);
  });

  it('pide al servidor los eventos posteriores al último visto', () => {
    const env = makeEnv();
    const store = new AgentSession(env.deps);
    seed(store, 'a');
    pushAll(env.streams[0], MANUAL.events.slice(0, 5));
    expect(env.streams[0].getSeq()).toBe(MANUAL.events[4].sequence);
  });

  it('avisa de que el servidor responde cuando el socket conecta', () => {
    const env = makeEnv();
    const store = new AgentSession(env.deps);
    seed(store, 'a');
    env.streams[0].onStatus('connecting');
    expect(env.deps.onRuntimeActive).not.toHaveBeenCalled();
    env.streams[0].onStatus('connected');
    expect(env.deps.onRuntimeActive).toHaveBeenCalledWith(true);
  });
});

describe('dos sesiones a la vez', () => {
  it('cada una recibe solo sus eventos y llega al estado esperado', () => {
    const envA = makeEnv();
    const envB = makeEnv();
    const a = new AgentSession(envA.deps);
    const b = new AgentSession(envB.deps);
    a.setSession(MANUAL.initial.session);
    b.setSession({ ...MANUAL.initial.session, sessionId: 'otra' });
    const sim = fixtures.find((f) => f.name === 'simulator_mission');
    pushAll(envA.streams[0], MANUAL.events);
    pushAll(envB.streams[0], sim.events);
    expect(a.getState().events).toHaveLength(MANUAL.events.length);
    expect(b.getState().events).toHaveLength(sim.events.length);
    expect(a.getState().nodes.length).toBe(golden[MANUAL.name].final.nodes.length);
    expect(b.getState().nodes.length).toBe(golden.simulator_mission.final.nodes.length);
    expect(Object.keys(a.getState().decisionsMap)).not.toEqual(Object.keys(b.getState().decisionsMap));
  });

  it('un evento de una no cambia a la otra (ni su referencia)', () => {
    const env = makeEnv();
    const a = new AgentSession(env.deps);
    const b = new AgentSession(makeEnv().deps);
    seed(a, 'a');
    seed(b, 'b');
    const before = b.getState();
    pushAll(env.streams[0], MANUAL.events.slice(0, 6));
    expect(b.getState()).toBe(before);
  });

  it('el registro abre una sesión por panel y cerrar un panel cierra SOLO su socket', () => {
    const streams = [];
    const registry = createSessionRegistry((panelId) => {
      const env = makeEnv();
      env.api.createWebSocketStream.mockImplementation((sid) => { const s = { sid, panelId, closed: false, close() { s.closed = true; } }; streams.push(s); return s; });
      return env.deps;
    });
    const p1 = registry.open('p1');
    const p2 = registry.open('p2');
    expect(registry.open('p1')).toBe(p1);
    seed(p1, 'uno');
    seed(p2, 'dos');
    expect(registry.ids()).toEqual(['p1', 'p2']);
    registry.close('p1');
    expect(streams.find((s) => s.sid === 'uno').closed).toBe(true);
    expect(streams.find((s) => s.sid === 'dos').closed).toBe(false);
    expect(registry.get('p1')).toBeNull();
    registry.closeAll();
    expect(streams.every((s) => s.closed)).toBe(true);
    expect(registry.ids()).toEqual([]);
  });
});

describe('configuración propia de cada panel (FE-011)', () => {
  const two = () => {
    const seen = [];
    const mk = () => makeEnv({ deps: { onConfigChange: (c) => seen.push(c) } });
    const a = new AgentSession(mk().deps, { config: { llmProvider: 'groq', customModel: 'llama-70b', supervisor: 'laya', executionMode: 'local_restricted', maxSteps: 10 } });
    const b = new AgentSession(mk().deps, { config: { llmProvider: 'ollama', customModel: 'qwen', supervisor: 'kev', executionMode: 'container', maxSteps: 40 } });
    return { a, b, seen };
  };

  it('cada panel parte de la suya y cambiar una no toca la otra', () => {
    const { a, b } = two();
    const bBefore = b.getState().missionConfig;
    a.setMissionConfig((prev) => ({ ...prev, llmProvider: 'openai', customModel: 'gpt-x' }));
    expect(a.getState().missionConfig).toMatchObject({ llmProvider: 'openai', customModel: 'gpt-x', supervisor: 'laya' });
    expect(b.getState().missionConfig).toBe(bBefore);
    expect(b.getState().missionConfig).toMatchObject({ llmProvider: 'ollama', customModel: 'qwen', supervisor: 'kev', maxSteps: 40 });
  });

  it('la configuración dada se copia: cambiar el original después no afecta al panel', () => {
    const cfg = { llmProvider: 'groq' };
    const store = new AgentSession(makeEnv().deps, { config: cfg });
    cfg.llmProvider = 'otra';
    expect(store.getState().missionConfig.llmProvider).toBe('groq');
  });

  it('acepta un valor o una función y avisa de lo último usado', () => {
    const { a, seen } = two();
    a.setMissionConfig({ llmProvider: 'x' });
    a.setMissionConfig((prev) => ({ ...prev, maxSteps: 3 }));
    expect(seen).toEqual([{ llmProvider: 'x' }, { llmProvider: 'x', maxSteps: 3 }]);
  });

  it('el modelo propio de cada panel llega a las decisiones de su sesión', () => {
    const { a, b } = two();
    const ev = { type: 'action.proposed', node_id: 'a1', timestamp: '2026-11-15T12:30:00Z', sequence: 1, payload: { tool: 'read_file', step: 1 } };
    a.onMessage({ action: 'event', data: ev });
    b.onMessage({ action: 'event', data: ev });
    expect(a.getState().decisionsMap.a1.model).toBe('llama-70b');
    expect(b.getState().decisionsMap.a1.model).toBe('qwen');
  });

  it('newClean usa la configuración del propio panel', () => {
    const { a, b } = two();
    a.newClean();
    b.newClean();
    expect(a.getState().session.execution_mode).toBe('local_restricted');
    expect(b.getState().session.execution_mode).toBe('container');
    expect(a.getState().session.runtime.provider).toBe('GROQ + LAYA');
    expect(b.getState().session.runtime.provider).toBe('OLLAMA + KEV');
  });

  it('el registro abre cada panel con su configuración', () => {
    const registry = createSessionRegistry(() => makeEnv().deps);
    const p1 = registry.open('main', { config: { llmProvider: 'groq' } });
    const p2 = registry.open('p2', { config: { llmProvider: 'ollama', fullAccessConfirmed: false } });
    p1.setMissionConfig((c) => ({ ...c, supervisor: 'kev' }));
    expect(p1.getState().missionConfig).toEqual({ llmProvider: 'groq', supervisor: 'kev' });
    expect(p2.getState().missionConfig).toEqual({ llmProvider: 'ollama', fullAccessConfirmed: false });
  });
});

describe('registro de sesiones: avisos y ciclo de vida del conjunto', () => {
  const build = () => {
    const streams = [];
    const registry = createSessionRegistry(() => {
      const env = makeEnv();
      env.api.createWebSocketStream.mockImplementation((sid) => { const s = { sid, closed: false, close() { s.closed = true; } }; streams.push(s); return s; });
      return env.deps;
    });
    return { registry, streams };
  };

  it('avisa de cualquier cambio de cualquier sesión y de abrir o cerrar paneles', () => {
    const { registry } = build();
    const listener = vi.fn();
    registry.subscribe(listener);
    const v0 = registry.getVersion();
    const a = registry.open('a');
    expect(registry.getVersion()).toBeGreaterThan(v0);
    const b = registry.open('b');
    const before = registry.getVersion();
    a.setIsRunning(true);
    b.setIsRunning(true);
    expect(registry.getVersion()).toBe(before + 2);
    registry.close('a');
    expect(registry.getVersion()).toBe(before + 3);
    a.setIsRunning(false);                                  // una sesión cerrada ya no avisa
    expect(registry.getVersion()).toBe(before + 3);
    expect(listener).toHaveBeenCalled();
  });

  it('desmontar y volver a montar el conjunto (StrictMode) reconecta cada sesión y conserva los avisos', () => {
    const { registry, streams } = build();
    const a = registry.open('a');
    const b = registry.open('b');
    seed(a, 'sa');
    seed(b, 'sb');
    registry.disposeAll();
    expect(streams.every((s) => s.closed)).toBe(true);
    registry.activateAll();
    expect(streams.filter((s) => !s.closed).map((s) => s.sid).sort()).toEqual(['sa', 'sb']);
    const v = registry.getVersion();
    a.setIsRunning(true);
    expect(registry.getVersion()).toBe(v + 1);               // el registro sigue suscrito tras dispose + activate
  });

  it('entrega cada evento ya aplicado al estado, y solo los de su sesión', () => {
    const seen = [];
    const env = makeEnv({ deps: { onEvent: (ev) => seen.push(ev.type) } });
    const store = new AgentSession(env.deps);
    seed(store);
    pushAll(env.streams[0], MANUAL.events.slice(0, 3));
    expect(seen).toEqual(MANUAL.events.slice(0, 3).map((e) => e.type));
    store.dispose();
    pushAll(env.streams[0], MANUAL.events.slice(3, 5));
    expect(seen).toHaveLength(3);
  });
});

describe('suscripción', () => {
  it('avisa una vez por cambio y una sola vez dentro de un lote', () => {
    const store = new AgentSession(makeEnv().deps);
    const listener = vi.fn();
    const off = store.subscribe(listener);
    store.setIsRunning(true);
    expect(listener).toHaveBeenCalledTimes(1);
    store.setIsRunning(true);                         // sin cambio
    expect(listener).toHaveBeenCalledTimes(1);
    store.batch(() => { store.setIsRunning(false); store.setIsPaused(true); store.log('INFO', 'x'); });
    expect(listener).toHaveBeenCalledTimes(2);
    off();
    store.setIsRunning(true);
    expect(listener).toHaveBeenCalledTimes(2);
  });
});

describe('acciones', () => {
  it('startMission: fija la sesión, abre su socket, guarda el chat bajo chatId y registra la lista', async () => {
    const env = makeEnv();
    const store = new AgentSession(env.deps);
    const initialChatId = store.chatId;
    store.setChatMessages([{ id: 'u', role: 'user', text: 'hola' }, { id: 'a', role: 'assistant' }]);
    await store.startMission({ goal: 'haz algo', execution_mode: 'full_access', llm_provider: 'simulator', supervisor: 'laya', max_steps: 3, workflow_id: 'wf' });
    const s = store.getState();
    expect(s.session).toMatchObject({ sessionId: 'run-1', chatId: initialChatId, goal: 'haz algo', status: 'Active', execution_mode: 'full_access' });
    expect(s.chatId).toBe(initialChatId);
    expect(s.isRunning).toBe(true);
    expect(s.followExecution).toEqual({ workflowId: 'wf', executionId: 'wfx-run-1' });
    expect(s.nodes).toHaveLength(1);
    expect(s.logs[0].message).toContain('#run-1');
    expect(env.streams.map((x) => x.sid)).toEqual(['run-1']);
    expect(env.deps.chats.chats[initialChatId]).toHaveLength(2);
    expect(env.sessionsList.map((x) => x.session_id)).toEqual(['run-1']);
    expect(env.api.runMission).toHaveBeenCalledWith(expect.objectContaining({ goal: 'haz algo', chat_id: initialChatId, step_delay_ms: 1000, supervisor: 'laya' }));
  });

  it('startMission: la cascada se pide al configurador y un fallo deja la sesión parada con el error en el registro', async () => {
    const env = makeEnv({ api: { runMission: vi.fn(async () => { throw new Error('HTTP 500'); }) } });
    const store = new AgentSession(env.deps);
    await store.startMission({ goal: 'x', llm_provider: 'simulator', supervisor: 'cascade' });
    expect(env.api.runMission).toHaveBeenCalledWith(expect.objectContaining({ decision_model: { provider: 'cascade' }, supervisor: 'cascade' }));
    expect(store.getState().isRunning).toBe(false);
    expect(store.getState().logs.at(-1)).toMatchObject({ level: 'ERROR', message: 'No se pudo iniciar la misión: HTTP 500' });
    expect(env.streams).toHaveLength(0);
  });

  it('startMission: conserva chatId estable e historial íntegro entre misiones consecutivas sin recortes ni copias por sid (R-082)', async () => {
    const env = makeEnv();
    const store = new AgentSession(env.deps);
    store.newClean();
    const stableChatId = store.chatId;
    store.setChatMessages([{ id: 'u1', role: 'user' }, { id: 'a1', role: 'assistant' }]);
    await store.startMission({ goal: 'primera', llm_provider: 'agy', supervisor: 'laya' });
    expect(store.sid).toBe('run-1');
    expect(store.chatId).toBe(stableChatId);
    expect(env.deps.chats.chats[stableChatId]).toHaveLength(2);

    store.setChatMessages([{ id: 'u1' }, { id: 'a1' }, { id: 'u2' }, { id: 'a2' }]);
    env.api.runMission.mockResolvedValueOnce({ data: { session_id: 'run-2', chat_id: stableChatId } });
    await store.startMission({ goal: 'segunda', llm_provider: 'agy', supervisor: 'laya' });
    expect(store.sid).toBe('run-2');
    expect(store.chatId).toBe(stableChatId);
    expect(env.api.runMission).toHaveBeenNthCalledWith(1, expect.objectContaining({ chat_id: stableChatId }));
    expect(env.api.runMission).toHaveBeenNthCalledWith(2, expect.objectContaining({ chat_id: stableChatId }));
    expect(env.deps.chats.chats[stableChatId]).toHaveLength(4);
    expect(env.deps.chats.chats['run-1']).toBeUndefined();
    expect(env.deps.chats.chats['run-2']).toBeUndefined();
  });

  it('pause / resume / stop', async () => {
    const env = makeEnv();
    const store = new AgentSession(env.deps);
    seed(store, 'a');
    store.setIsRunning(true);
    await store.pause();
    expect(env.api.pauseMission).toHaveBeenCalledWith('a');
    expect(store.getState().isPaused).toBe(true);
    await store.resume();
    expect(store.getState().isPaused).toBe(false);
    store.setIsPaused(true);
    await store.stop();
    expect(env.api.stopMission).toHaveBeenCalledWith('a');
    expect(store.getState()).toMatchObject({ isRunning: false, isPaused: false });
    expect(store.getState().logs.map((l) => l.message)).toEqual(expect.arrayContaining(['Misión pausada por el operador.', 'Misión reanudada por el operador.', 'Misión detenida.']));
  });

  it('startMission reenvía los campos de doble confirmación y auditoría de agy (FE-016)', async () => {
    const env = makeEnv();
    const store = new AgentSession(env.deps);
    await store.startMission({
      goal: 'edita a.txt', llm_provider: 'agy', supervisor: 'laya',
      agy_tools: ['file_write'], agy_tools_ack: ['file_write'],
      agy_tools_critical_confirmed: true,
      agy_tools_config_confirmed_at: '2026-11-17T18:00:00Z',
      agy_tools_launch_confirmed_at: '2026-11-17T18:00:04Z',
    });
    expect(env.api.runMission).toHaveBeenCalledWith(expect.objectContaining({
      agy_tools: ['file_write'],
      agy_tools_ack: ['file_write'],
      agy_tools_critical_confirmed: true,
      agy_tools_config_confirmed_at: '2026-11-17T18:00:00Z',
      agy_tools_launch_confirmed_at: '2026-11-17T18:00:04Z',
    }));
    expect(store.getState().session.agyToolsEnabled).toEqual({ groups: ['file_write'], titles: ['file_write'] });
  });

  it('startMission reenvía reasoning_level cuando se configura (S1G-02)', async () => {
    const env = makeEnv();
    const store = new AgentSession(env.deps);
    await store.startMission({
      goal: 'revisa tests', llm_provider: 'gemini', llm_model: 'gemini-3.6-flash', reasoning_level: 'low', supervisor: 'laya',
    });
    expect(env.api.runMission).toHaveBeenCalledWith(expect.objectContaining({
      llm_provider: 'gemini',
      llm_model: 'gemini-3.6-flash',
      reasoning_level: 'low',
    }));
  });

  it('startMission limpia finalAnswer y reinicia maxSeq de forma determinista incluso si llega un evento tardío durante runMission', async () => {
    let duringCall = null;
    let seqAtNewSocket = null;
    const env = makeEnv({
      api: {
        createWebSocketStream: vi.fn((sid, onMessage, onStatus, getSeq) => {
          if (sid === 'run-2') seqAtNewSocket = getSeq();
          const s = { sid, onMessage, onStatus, getSeq, closed: false, close: vi.fn(() => { s.closed = true; }) };
          env.streams.push(s);
          return s;
        }),
        runMission: vi.fn(async (cfg) => {
          duringCall = { ...store.getState().session, maxSeq: store.getState().maxSeq };
          // Simula un evento tardío de la misión anterior justo antes de recibir la respuesta de la nueva
          store.set('maxSeq', 19);
          return { data: { session_id: 'run-2', chat_id: cfg.chat_id, execution_mode: cfg.execution_mode } };
        }),
      },
    });
    const store = new AgentSession(env.deps);
    store.set('maxSeq', 14);
    store.setSession((prev) => ({ ...prev, sessionId: 'run-1', status: 'Completed', finalAnswer: 'respuesta previa' }));
    await store.startMission({ goal: 'segunda', llm_provider: 'agy', supervisor: 'laya', agy_tools: ['commands'], agy_tools_ack: ['commands'], agy_tools_critical_confirmed: true });
    expect(duringCall).toMatchObject({ status: 'Starting', finalAnswer: null, maxSeq: 0, agyToolsEnabled: { groups: ['commands'], titles: ['commands'] } });
    expect(seqAtNewSocket).toBe(0);
    expect(store.getState().maxSeq).toBe(0);
  });

  it('pause no cambia nada si el servidor falla', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const env = makeEnv({ api: { pauseMission: vi.fn(async () => { throw new Error('x'); }) } });
    const store = new AgentSession(env.deps);
    seed(store, 'a');
    await store.pause();
    expect(store.getState().isPaused).toBe(false);
    warn.mockRestore();
  });

  it('newClean: genera nuevo chatId, libera el CLI anterior si estaba ocioso y limpia chat/grafo', () => {
    const env = makeEnv();
    const store = new AgentSession(env.deps, { config: { executionMode: 'local_restricted', llmProvider: 'simulator', supervisor: 'laya' } });
    const prevChatId = store.chatId;
    store.setChatMessages([{ id: 'x' }]);
    store.newClean();
    const s = store.getState();
    expect(env.api.releaseChatCli).toHaveBeenCalledWith(prevChatId);
    expect(store.chatId).toMatch(/^c-/);
    expect(store.chatId).not.toBe(prevChatId);
    expect(s.chatId).toBe(store.chatId);
    expect(s.session.sessionId).toMatch(/^s-[a-z0-9]+$/);
    expect(s.session.execution_mode).toBe('local_restricted');
    expect(s.chatMessages).toEqual([]);
    expect(s.nodes).toHaveLength(1);
    expect(env.ui.closeDrawer).toHaveBeenCalled();
    expect(env.ui.showLive).toHaveBeenCalled();
    expect(env.streams.map((x) => x.sid)).toEqual([s.session.sessionId]);
  });

  it('newClean no libera el CLI si había una misión en curso o si se indica releasePrevious=false', () => {
    const env = makeEnv();
    const store = new AgentSession(env.deps);
    store.setIsRunning(true);
    store.newClean();
    expect(env.api.releaseChatCli).not.toHaveBeenCalled();
    store.newClean({ releasePrevious: false });
    expect(env.api.releaseChatCli).not.toHaveBeenCalled();
  });

  it('approve: registra la aprobación y actualiza decisión, nodo y métricas; si el servidor falla, avisa y no cambia', async () => {
    const env = makeEnv();
    const store = new AgentSession(env.deps);
    seed(store);
    pushAll(env.streams[0], MANUAL.events);
    const review = Object.entries(store.getState().decisionsMap).find(([, d]) => d.status === 'REVIEW');
    expect(review).toBeTruthy();
    const [nodeId, dec] = review;
    const before = store.getState().session.metrics;
    await store.approve(dec.decisionId, nodeId);
    const s = store.getState();
    expect(env.api.confirmDecision).toHaveBeenCalledWith(dec.decisionId, true, 'Authorized from Decision Inspector', 'operator_admin', 'operator');
    expect(s.decisionsMap[nodeId].status).toBe('ALLOW');
    expect(s.decisionsMap[nodeId].capability.issued).toBe(true);
    expect(s.nodes.find((n) => n.id === nodeId).status).toBe('ALLOW');
    expect(s.session.metrics.allowed).toBe(before.allowed + 1);
    expect(s.session.metrics.review).toBe(Math.max(0, before.review - 1));
    expect(s.logs.at(-1).message).toContain('autorizada por el operador');

    env.api.confirmDecision.mockRejectedValueOnce(new Error('HTTP 409'));
    const frozen = store.getState();
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    await store.approve(dec.decisionId, nodeId);
    expect(env.notify).toHaveBeenCalledWith('No se pudo registrar la aprobación: HTTP 409');
    expect(store.getState()).toBe(frozen);
  });

  it('approve con rememberScope envía el alcance y avisa cuando el servidor guarda la regla', async () => {
    const env = makeEnv({
      api: {
        confirmDecision: vi.fn(async () => ({
          data: {
            decision_id: 'd_1',
            status: 'ALLOW',
            saved_rule: { rule_id: 'ar_1', scope: 'workspace', label: 'run_command · git push' },
          },
        })),
      },
    });
    const store = new AgentSession(env.deps);
    seed(store);
    pushAll(env.streams[0], MANUAL.events);
    const [nodeId, dec] = Object.entries(store.getState().decisionsMap).find(([, d]) => d.status === 'REVIEW');
    const ok = await store.approve(dec.decisionId, nodeId, { rememberScope: 'workspace' });
    expect(ok).toBe(true);
    expect(env.api.confirmDecision).toHaveBeenCalledWith(
      dec.decisionId,
      true,
      'Authorized from Decision Inspector',
      'operator_admin',
      'operator',
      { rememberScope: 'workspace' },
    );
    expect(env.notify).toHaveBeenCalledWith(
      expect.stringContaining('run_command · git push'),
      { tone: 'info' },
    );
    expect(store.getState().logs.at(-1).message).toContain('recordada');
  });

  it('reject: bloquea decisión y nodo y deja un mensaje del operador en el chat', async () => {
    const env = makeEnv();
    const store = new AgentSession(env.deps);
    seed(store);
    pushAll(env.streams[0], MANUAL.events);
    store.sid = 'rec-fixture';
    const [nodeId, dec] = Object.entries(store.getState().decisionsMap).find(([, d]) => d.status === 'REVIEW');
    await store.reject(dec.decisionId, 'no me fío', nodeId);
    const s = store.getState();
    expect(env.api.rejectDecision).toHaveBeenCalledWith(dec.decisionId, 'no me fío', 'operator_admin', 'operator');
    expect(s.decisionsMap[nodeId]).toMatchObject({ status: 'BLOCKED', reason: 'no me fío' });
    expect(s.nodes.find((n) => n.id === nodeId).status).toBe('BLOCK');
    expect(s.chatMessages.at(-1)).toMatchObject({ role: 'operator', text: 'Rechazado: no me fío' });
    expect(env.deps.chats.chats[store.chatId]).toHaveLength(1);
    expect(s.logs.at(-1)).toMatchObject({ level: 'ERROR' });
  });

  it('execute: registra el resultado en el registro de la sesión', async () => {
    const env = makeEnv();
    const store = new AgentSession(env.deps);
    await store.execute('d_1', { token: 'cap' });
    expect(env.api.executeDecision).toHaveBeenCalledWith('d_1', 'cap');
    expect(store.getState().logs.at(-1)).toMatchObject({ level: 'INFO', message: 'Ejecución en el sandbox terminada (5 ms): hecho' });
    env.api.executeDecision.mockRejectedValueOnce(new Error('denegado'));
    await store.execute('d_1', null);
    expect(store.getState().logs.at(-1)).toMatchObject({ level: 'ERROR', message: 'La ejecución falló: denegado' });
  });

  it('selectNode: abre el paso y pide el detalle de la decisión', () => {
    const env = makeEnv();
    const store = new AgentSession(env.deps);
    store.selectNode('a1');
    expect(store.getState().selectedNodeId).toBe('a1');
    expect(env.ui.openStep).toHaveBeenCalled();
    expect(env.api.fetchDecisionDetail).toHaveBeenCalledWith('d_a1');
    env.api.fetchDecisionDetail.mockClear();
    store.selectNode('start');
    expect(env.api.fetchDecisionDetail).not.toHaveBeenCalled();
  });
});

describe('loadSession', () => {
  const snapshot = (sid, extra = {}) => ({ data: { session_id: sid, goal: `meta ${sid}`, status: 'Completed', execution_mode: 'local_restricted', summary: { total_decisions: 3, allowed_count: 2, blocked_count: 1, review_count: 0 }, created_at: '2026-11-15T12:00:00Z', ...extra } });

  it('carga snapshot, adopta chat_id del servidor, reconstruye el chat bajo chatId y abre el socket con maxSeq=0', async () => {
    let seqAtOpen = null;
    const env = makeEnv({
      api: {
        fetchSession: vi.fn(async (sid) => snapshot(sid, { chat_id: 'c-server-1' })),
        fetchAllEvents: vi.fn(async () => MANUAL.events.slice(0, 4)),
        createWebSocketStream: vi.fn((sid, onMessage, onStatus, getSeq) => {
          seqAtOpen = getSeq();
          const s = { sid, onMessage, onStatus, getSeq, closed: false, close: vi.fn(() => { s.closed = true; }) };
          env.streams.push(s);
          return s;
        }),
      },
    });
    env.deps.rebuildChat = vi.fn(() => [{ id: 'r', role: 'user', text: 'reconstruido' }]);
    const store = new AgentSession(env.deps);
    store.set('maxSeq', 42);
    await store.loadSession('old-1');
    const s = store.getState();
    expect(seqAtOpen).toBe(0);
    expect(store.chatId).toBe('c-server-1');
    expect(s.chatId).toBe('c-server-1');
    expect(s.session).toMatchObject({ sessionId: 'old-1', chatId: 'c-server-1', goal: 'meta old-1', status: 'Completed', metrics: { totalDecisions: 3, allowed: 2, blocked: 1, review: 0 } });
    expect(s.events.map((e) => e.sequence)).toEqual(MANUAL.events.slice(0, 4).map((e) => e.sequence).reverse());
    expect(s.chatMessages).toEqual([{ id: 'r', role: 'user', text: 'reconstruido' }]);
    expect(env.deps.chats.chats['c-server-1']).toHaveLength(1);
    expect(env.streams.map((x) => x.sid)).toEqual(['old-1']);
    expect(env.ui.showLive).toHaveBeenCalled();
    expect(s.logs.at(-1).message).toBe('Sesión #old-1 cargada exitosamente.');
  });

  it('lee el chat guardado retrocompatible por sid cuando el snapshot legacy no trae chat_id y no lo reconstruye', async () => {
    const env = makeEnv({ api: { fetchSession: vi.fn(async (sid) => snapshot(sid)) } });
    env.deps.chats.chats['old-2'] = [{ id: 'guardado' }];
    const store = new AgentSession(env.deps);
    await store.loadSession('old-2');
    expect(store.getState().chatMessages).toEqual([{ id: 'guardado' }]);
    expect(env.deps.rebuildChat).not.toHaveBeenCalled();
  });

  it('sin snapshot en el servidor conserva el chatId preferido y su historial local (servidor reiniciado o misión purgada)', async () => {
    const env = makeEnv();
    env.deps.chats.chats['c-persisted'] = [{ id: 'local-1', role: 'user', text: 'previo' }];
    const store = new AgentSession(env.deps, { chatId: 'c-persisted' });
    await store.loadSession('fantasma', { chatId: 'c-persisted' });
    expect(store.chatId).toBe('c-persisted');
    expect(store.getState().chatMessages).toEqual([{ id: 'local-1', role: 'user', text: 'previo' }]);
    expect(store.getState().session.sessionId).toBe('fantasma');
    expect(env.streams.map((x) => x.sid)).toEqual(['fantasma']);
  });

  it('restoreChat preserva chatId e historial local sin disparar releaseChatCli ni abrir socket', () => {
    const env = makeEnv();
    env.deps.chats.chats['c-restored'] = [{ id: 'm1', role: 'user', text: 'hola' }];
    const store = new AgentSession(env.deps);
    store.restoreChat('c-restored', 's-purged');
    expect(store.chatId).toBe('c-restored');
    expect(store.getState().chatMessages).toEqual([{ id: 'm1', role: 'user', text: 'hola' }]);
    expect(store.getState().session.sessionId).toBe('ready');
    expect(env.api.releaseChatCli).not.toHaveBeenCalled();
    expect(env.streams).toHaveLength(0);
  });

  it('si se pide otra sesión mientras la primera carga, el historial de la primera se descarta', async () => {
    let release;
    const slow = new Promise((r) => { release = r; });
    const env = makeEnv({ api: { fetchSession: vi.fn(async (sid) => snapshot(sid)), fetchAllEvents: vi.fn(async (sid) => (sid === 'lenta' ? slow : [])) } });
    const store = new AgentSession(env.deps);
    const first = store.loadSession('lenta');
    await vi.advanceTimersByTimeAsync(0);
    await store.loadSession('rapida');
    release(MANUAL.events.slice(0, 4));
    await first;
    expect(store.getState().events).toEqual([]);                      // nada de «lenta» pisó a «rapida»
    expect(store.sid).toBe('rapida');
  });
});

describe('chat compartido (R-082)', () => {
  it('updateChat guarda bajo chatId, lo deja como el más reciente y persiste una vez', () => {
    const env = makeEnv();
    const store = new AgentSession(env.deps, { chatId: 'c-a' });
    store.updateChat([{ id: 1 }]);
    store.chatId = 'c-b';
    store.updateChat([{ id: 2 }]);
    store.chatId = 'c-a';
    store.updateChat((prev) => [...prev, { id: 3 }]);
    expect(Object.keys(env.deps.chats.chats)).toEqual(['c-b', 'c-a']);
    vi.advanceTimersByTime(50);
    expect(env.persisted).toHaveBeenCalledTimes(1);
    expect(env.persisted.mock.calls[0][0]).toBe(env.deps.chats.chats);
  });

  it('dos paneles concurrentes tienen chatId distintos y comparten registro sin pisarse', async () => {
    const chats = createChatRegistry({ load: () => ({}), persist: vi.fn(), delayMs: 10 });
    const envA = makeEnv({ deps: { chats } });
    const envB = makeEnv({ deps: { chats } });
    const registry = createSessionRegistry((panelId) => (panelId === 'main' ? envA.deps : envB.deps));
    const a = registry.open('main');
    const b = registry.open('p2');
    expect(a.chatId).not.toBe(b.chatId);
    a.updateChat([{ id: 'de-a' }]);
    b.updateChat([{ id: 'de-b' }]);
    await a.startMission({ goal: 'misión A', llm_provider: 'agy', supervisor: 'laya' });
    await b.startMission({ goal: 'misión B', llm_provider: 'agy', supervisor: 'laya' });
    expect(envA.api.runMission).toHaveBeenCalledWith(expect.objectContaining({ chat_id: a.chatId }));
    expect(envB.api.runMission).toHaveBeenCalledWith(expect.objectContaining({ chat_id: b.chatId }));
    expect(chats.get(a.chatId)).toEqual([{ id: 'de-a' }]);
    expect(chats.get(b.chatId)).toEqual([{ id: 'de-b' }]);
  });

  it('chatRegistry.get ofrece lectura de respaldo por sid cuando no existe entrada por chatId', () => {
    const chats = createChatRegistry({ load: () => ({ 's-legacy': [{ id: 'old' }] }), persist: vi.fn(), delayMs: 10 });
    expect(chats.get('c-new', 's-legacy')).toEqual([{ id: 'old' }]);
    chats.touch('c-new', [{ id: 'new' }]);
    expect(chats.get('c-new', 's-legacy')).toEqual([{ id: 'new' }]);
  });
});

describe('demostración', () => {
  it('loadDemo deja un estado completo y coherente', () => {
    const store = new AgentSession(makeEnv().deps);
    store.loadDemo();
    const s = store.getState();
    expect(s.selectedNodeId).toBe('node-5');
    expect(s.chatMessages).toHaveLength(2);
    expect(asJson(s.isRunning)).toBe(false);
  });
});
