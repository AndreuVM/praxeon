// Modelos disponibles por proveedor para el chat.
// Se actualizan automáticamente desde el servidor (`/v1/providers/models`), con caché local para respuesta inmediata
// y respaldo integrado (`BUILTIN_MODELS`, alineado con `PROVIDER_PRESETS` de `praxeon/agent_llm.py`).

import { fetchProviderModels, refreshProviderModels as apiRefreshProviderModels } from '../services/api';

export const PROVIDERS = [
  { value: 'simulator', label: 'Simulado (offline)' },
  { value: 'groq', label: 'Groq' },
  { value: 'ollama', label: 'Ollama' },
  { value: 'gemini', label: 'Gemini' },
  { value: 'openai', label: 'OpenAI' },
  { value: 'anthropic', label: 'Claude (Anthropic)' },
  { value: 'claude_cli', label: 'Claude CLI (suscripción)' },
  { value: 'agy', label: 'Antigravity CLI (agy)' },
  { value: 'openrouter', label: 'OpenRouter' },
];

export const REASONING_LEVELS = [
  { value: '', label: 'Por defecto del modelo' },
  { value: 'off', label: 'Sin razonamiento (off)' },
  { value: 'low', label: 'Bajo (low)' },
  { value: 'medium', label: 'Medio (medium)' },
  { value: 'high', label: 'Alto (high)' },
];

export const BUILTIN_MODELS = {
  groq: ['llama-3.3-70b-versatile', 'qwen-2.5-coder-32b', 'deepseek-r1-distill-llama-70b', 'llama-3.1-8b-instant'],
  ollama: ['qwen2.5-coder:7b', 'qwen2.5-coder:1.5b', 'qwen2.5-coder:14b', 'llama3.2:3b', 'deepseek-r1:7b', 'mistral:7b'],
  gemini: [
    'gemini-3.8-flash', 'gemini-4-neon', 'gemini-4-hydrogen', 'gemini-4-carbon', 'gemini-4-argon',
    'gemini-3.7-flash', 'gemini-3.6-flash', 'gemma-4-31b-it', 'gemma-4-26b-a4b-it', 'gemini-2.5-pro', 'gemini-2.5-flash',
  ],
  openai: ['gpt-4o-mini', 'gpt-4o', 'gpt-4.1-mini', 'gpt-4.1', 'o4-mini'],
  anthropic: ['claude-sonnet-5-5', 'claude-opus-5-5', 'claude-haiku-5-5', 'claude-fable-5-1'],
  claude_cli: ['sonnet', 'opus', 'fable', 'haiku'],
  // El primero es el predeterminado (el mismo que usa el servidor). Primero los de 2-5 s por turno; al final los de más esfuerzo y argon/carbon (3-5 veces más lentos).
  agy: [
    'gemini-3.8-flash-medium', 'gemini-3.8-flash-low',
    'gemini-4-neon-medium', 'gemini-4-neon-low',
    'gemini-4-hydrogen-low', 'claude-sonnet-5-5-low', 'gpt-oss-120b-medium',
    'claude-sonnet-5-5-medium', 'claude-opus-5-5-low', 'claude-opus-5-5-medium', 'gemini-4-hydrogen-medium',
    'gemini-3.8-flash-high', 'gemini-4-neon-high', 'gemini-4-neon-xhigh',
    'claude-sonnet-5-5-high', 'claude-opus-5-5-high', 'gemini-4-hydrogen-high', 'gemini-4-hydrogen-xhigh',
    'gemini-4-argon-low', 'gemini-4-argon-medium', 'gemini-4-argon-high',
    'gemini-4-carbon-low', 'gemini-4-carbon-medium', 'gemini-4-carbon-high',
  ],
  openrouter: ['qwen/qwen-2.5-coder-32b-instruct:free', 'meta-llama/llama-3.3-70b-instruct:free', 'deepseek/deepseek-r1:free'],
};

const CUSTOM_KEY = 'praxeon_custom_models';
const CHOICE_KEY = 'praxeon_model_choice';
const LIVE_CACHE_KEY = 'praxeon_live_models_v1';
const CLIENT_SYNC_COOLDOWN_MS = 60_000;

function readJson(key) {
  try {
    if (typeof localStorage === 'undefined') return {};
    const value = JSON.parse(localStorage.getItem(key) || '{}');
    return value && typeof value === 'object' ? value : {};
  } catch {
    return {};
  }
}

function writeJson(key, value) {
  try {
    if (typeof localStorage === 'undefined') return;
    localStorage.setItem(key, JSON.stringify(value));
  } catch {
    /* sin almacenamiento: la lista dura lo que dure la ventana */
  }
}

// ---------------------------------------------------------------------------
// Estado reactivo del catálogo vivo sincronizado con el servidor
// ---------------------------------------------------------------------------

let liveCatalog = readJson(LIVE_CACHE_KEY);
let catalogVersion = 0;
let lastSyncAt = 0;
let inflightSync = null;
let pollTimer = null;
let pollAttempts = 0;
const listeners = new Set();

function emitChange() {
  catalogVersion += 1;
  for (const fn of listeners) {
    try {
      fn();
    } catch {
      /* aislar suscriptores */
    }
  }
}

export function subscribeModelCatalog(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function getCatalogVersion() {
  return catalogVersion;
}

export function applyLiveCatalog(providersMap) {
  if (!providersMap || typeof providersMap !== 'object') return;
  let changed = false;
  const next = { ...liveCatalog };
  for (const [pid, entry] of Object.entries(providersMap)) {
    if (!entry || typeof entry !== 'object') continue;
    const models = Array.isArray(entry.models) ? [...new Set(entry.models.filter((m) => typeof m === 'string' && m.trim()))] : [];
    const prev = next[pid];
    // No sobrescribir una caché en vivo válida con un fallback estático vacío
    if (models.length === 0 && prev && Array.isArray(prev.models) && prev.models.length > 0 && prev.source !== 'static') {
      next[pid] = { ...prev, note: entry.note ?? prev.note, error: entry.error ?? null };
      changed = true;
      continue;
    }
    next[pid] = {
      provider_id: pid,
      default_model: entry.default_model || models[0] || '',
      models,
      labels: entry.labels && typeof entry.labels === 'object' ? entry.labels : {},
      source: entry.source || 'static',
      updated_at: entry.updated_at || null,
      auto_refresh_supported: entry.auto_refresh_supported !== false,
      note: entry.note || null,
      error: entry.error || null,
    };
    changed = true;
  }
  if (changed) {
    liveCatalog = next;
    // Guardar solo entradas con modelos válidos (jamás credenciales)
    const persistable = {};
    for (const [pid, entry] of Object.entries(next)) {
      if (entry && Array.isArray(entry.models) && entry.models.length > 0 && (entry.source === 'live' || entry.source === 'cache')) {
        persistable[pid] = {
          provider_id: pid,
          default_model: entry.default_model,
          models: entry.models,
          labels: entry.labels,
          source: 'cache',
          updated_at: entry.updated_at,
          auto_refresh_supported: entry.auto_refresh_supported,
        };
      }
    }
    writeJson(LIVE_CACHE_KEY, persistable);
    emitChange();
  }
}

export function catalogEntryFor(provider) {
  const entry = liveCatalog?.[provider];
  return entry && typeof entry === 'object' ? entry : null;
}

export function defaultModelFor(provider) {
  const entry = catalogEntryFor(provider);
  if (entry && entry.default_model && (entry.source === 'live' || entry.source === 'cache')) {
    return entry.default_model;
  }
  return (BUILTIN_MODELS[provider] || [])[0] || '';
}

function catalogModelsFor(provider) {
  const entry = catalogEntryFor(provider);
  if (entry && Array.isArray(entry.models) && entry.models.length > 0 && (entry.source === 'live' || entry.source === 'cache')) {
    return entry.models;
  }
  return BUILTIN_MODELS[provider] || [];
}

/**
 * Sincroniza en segundo plano con `GET /v1/providers/models` (con deduplicación y cooldown).
 * Si el servidor está terminando su refresco inicial (`refreshing: true`), hace hasta 2 re-lecturas suaves
 * para reflejar automáticamente los nuevos modelos sin que el usuario tenga que recargar.
 */
export function ensureLiveCatalog({ provider = null, force = false } = {}) {
  if (typeof window === 'undefined') return Promise.resolve(null);
  const now = Date.now();
  if (!force && !provider && inflightSync) return inflightSync;
  if (!force && !provider && lastSyncAt > 0 && now - lastSyncAt < CLIENT_SYNC_COOLDOWN_MS) {
    return Promise.resolve(liveCatalog);
  }

  const req = fetchProviderModels({ provider, refresh: false, autoRefresh: true })
    .then((res) => {
      const data = res?.data;
      if (data?.providers) {
        applyLiveCatalog(data.providers);
      }
      if (!provider) lastSyncAt = Date.now();

      if (data?.refreshing && pollAttempts < 3 && typeof setTimeout === 'function') {
        pollAttempts += 1;
        if (pollTimer) clearTimeout(pollTimer);
        pollTimer = setTimeout(() => {
          pollTimer = null;
          ensureLiveCatalog({ provider, force: true });
        }, 2000);
      } else if (!data?.refreshing) {
        pollAttempts = 0;
      }
      return data || null;
    })
    .finally(() => {
      if (inflightSync === req) inflightSync = null;
    });

  if (!provider) inflightSync = req;
  return req;
}

/**
 * Fuerza la consulta en vivo de uno o todos los proveedores (`POST /v1/providers/models/refresh`).
 * Admite `apiKey` y `baseUrl` efímeros (el servidor jamás los persiste).
 */
export async function syncProviderModels({ provider = null, force = true, apiKey = null, baseUrl = null } = {}) {
  const res = await apiRefreshProviderModels({ provider, force, apiKey, baseUrl });
  if (res?.data?.providers) {
    applyLiveCatalog(res.data.providers);
    if (!provider) lastSyncAt = Date.now();
    return { ok: true, data: res.data };
  }
  return { ok: false, error: res?.error || 'No se pudo actualizar el catálogo de modelos.' };
}

export function resetLiveCatalogForTests() {
  liveCatalog = {};
  lastSyncAt = 0;
  inflightSync = null;
  pollAttempts = 0;
  if (pollTimer) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
  emitChange();
}

export const hasModels = (provider) => provider !== 'simulator' && Boolean(BUILTIN_MODELS[provider] || catalogEntryFor(provider)?.models?.length);

export function customModels(provider) {
  const list = readJson(CUSTOM_KEY)[provider];
  return Array.isArray(list) ? list : [];
}

export function modelsFor(provider, extra = []) {
  const all = [...catalogModelsFor(provider), ...customModels(provider), ...extra.filter(Boolean)];
  return [...new Set(all)];
}

export function isBuiltin(provider, model) {
  return (BUILTIN_MODELS[provider] || []).includes(model);
}

export function isCatalogModel(provider, model) {
  return isBuiltin(provider, model) || catalogModelsFor(provider).includes(model);
}

export function addCustomModel(provider, model) {
  const name = String(model || '').trim();
  if (!name) return false;
  const all = readJson(CUSTOM_KEY);
  const list = Array.isArray(all[provider]) ? all[provider] : [];
  if (!list.includes(name) && !isCatalogModel(provider, name)) {
    writeJson(CUSTOM_KEY, { ...all, [provider]: [...list, name] });
    emitChange();
  }
  return true;
}

export function removeCustomModel(provider, model) {
  const all = readJson(CUSTOM_KEY);
  const list = Array.isArray(all[provider]) ? all[provider] : [];
  writeJson(CUSTOM_KEY, { ...all, [provider]: list.filter((m) => m !== model) });
  emitChange();
}

// Último modelo elegido en cada proveedor (vacío = el predeterminado del proveedor)
export function savedChoice(provider) {
  return String(readJson(CHOICE_KEY)[provider] || '');
}

export function saveChoice(provider, model) {
  writeJson(CHOICE_KEY, { ...readJson(CHOICE_KEY), [provider]: model || '' });
}
