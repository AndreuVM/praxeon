import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  BUILTIN_MODELS,
  addCustomModel,
  applyLiveCatalog,
  catalogEntryFor,
  defaultModelFor,
  ensureLiveCatalog,
  isCatalogModel,
  modelsFor,
  removeCustomModel,
  resetLiveCatalogForTests,
  subscribeModelCatalog,
  syncProviderModels,
} from './modelCatalog.js';

function createMemoryStorage() {
  const map = new Map();
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => { map.set(k, String(v)); },
    removeItem: (k) => { map.delete(k); },
    clear: () => { map.clear(); },
  };
}

describe('modelCatalog dinámico', () => {
  beforeEach(() => {
    const storage = createMemoryStorage();
    globalThis.localStorage = storage;
    globalThis.window = { localStorage: storage, location: { origin: 'http://127.0.0.1:8000', protocol: 'http:', host: '127.0.0.1:8000' }, dispatchEvent: () => {} };
    resetLiveCatalogForTests();
  });

  it('incluye los modelos nuevos como gemini-4-neon en los presets base de agy y gemini', () => {
    expect(BUILTIN_MODELS.agy).toContain('gemini-4-neon-medium');
    expect(BUILTIN_MODELS.agy).toContain('gemini-4-neon-high');
    expect(BUILTIN_MODELS.gemini).toContain('gemini-4-neon');
    expect(BUILTIN_MODELS.claude_cli).toContain('fable');
  });

  it('fusiona el catálogo en vivo con los modelos personalizados, notifica suscriptores y guarda caché en localStorage', () => {
    let ticks = 0;
    const unsub = subscribeModelCatalog(() => { ticks += 1; });

    addCustomModel('gemini', 'mi-modelo-experimental');
    applyLiveCatalog({
      gemini: {
        provider_id: 'gemini',
        default_model: 'gemini-4-neon',
        models: ['gemini-4-neon', 'gemini-5-aurora', 'gemini-3.8-flash'],
        labels: { 'gemini-5-aurora': 'Gemini 5 Aurora' },
        source: 'live',
        updated_at: '2026-11-30T11:30:00Z',
      },
    });

    expect(ticks).toBeGreaterThanOrEqual(1);
    expect(defaultModelFor('gemini')).toBe('gemini-4-neon');
    expect(modelsFor('gemini')).toEqual([
      'gemini-4-neon',
      'gemini-5-aurora',
      'gemini-3.8-flash',
      'mi-modelo-experimental',
    ]);
    expect(isCatalogModel('gemini', 'gemini-5-aurora')).toBe(true);
    expect(isCatalogModel('gemini', 'mi-modelo-experimental')).toBe(false);
    expect(catalogEntryFor('gemini')?.source).toBe('live');

    const persisted = JSON.parse(globalThis.localStorage.getItem('praxeon_live_models_v1') || '{}');
    expect(persisted.gemini.models).toContain('gemini-5-aurora');

    removeCustomModel('gemini', 'mi-modelo-experimental');
    expect(modelsFor('gemini')).not.toContain('mi-modelo-experimental');
    unsub();
  });

  it('sincroniza automáticamente vía /v1/providers/models y refresca en vivo con /v1/providers/models/refresh', async () => {
    const calls = [];
    globalThis.fetch = vi.fn(async (url, init) => {
      calls.push({ url, method: init?.method || 'GET', body: init?.body ? JSON.parse(init.body) : null });
      if (String(url).includes('/v1/providers/models/refresh')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            status: 'ok',
            data: {
              providers: {
                agy: {
                  provider_id: 'agy',
                  default_model: 'gemini-3.8-flash-medium',
                  models: ['gemini-3.8-flash-medium', 'gemini-4-neon-medium', 'gemini-4-neon-xhigh'],
                  source: 'live',
                  updated_at: '2026-11-30T11:35:00Z',
                },
              },
              refreshing: false,
            },
          }),
        };
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({
          status: 'ok',
          data: {
            providers: {
              gemini: {
                provider_id: 'gemini',
                default_model: 'gemini-3.8-flash',
                models: ['gemini-4-neon', 'gemini-3.8-flash'],
                source: 'cache',
                updated_at: '2026-11-30T11:30:00Z',
              },
            },
            refreshing: false,
          },
        }),
      };
    });

    await ensureLiveCatalog({ force: true });
    expect(modelsFor('gemini')).toEqual(['gemini-4-neon', 'gemini-3.8-flash']);

    const res = await syncProviderModels({ provider: 'agy', force: true });
    expect(res.ok).toBe(true);
    expect(modelsFor('agy')).toContain('gemini-4-neon-xhigh');
    expect(calls.some((c) => c.method === 'POST' && c.url.includes('/v1/providers/models/refresh'))).toBe(true);
  });
});
