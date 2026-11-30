import React, { useEffect, useState, useSyncExternalStore } from 'react';
import { Plus, RefreshCw, Trash2 } from 'lucide-react';
import {
  addCustomModel,
  catalogEntryFor,
  defaultModelFor,
  ensureLiveCatalog,
  getCatalogVersion,
  hasModels,
  isCatalogModel,
  modelsFor,
  removeCustomModel,
  subscribeModelCatalog,
  syncProviderModels,
} from '../utils/modelCatalog';

const field = {
  width: '100%',
  backgroundColor: 'var(--surface)',
  border: '1px solid var(--line)',
  borderRadius: '6px',
  padding: '4px 6px',
  color: 'var(--text)',
  fontSize: '11px',
  outline: 'none',
};

const SOURCE_LABELS = {
  live: 'En vivo',
  cache: 'Caché',
  static: 'Integrado',
};

/**
 * Lista de modelos del proveedor elegido (actualizada automáticamente desde el servidor + caché local).
 * Permite refrescar en vivo, añadir modelos propios y quitarlos.
 * value '' = el modelo predeterminado del proveedor.
 */
export default function ModelPicker({
  provider,
  value,
  onChange,
  disabled,
  apiKey = '',
  baseUrl = '',
  canRefresh = true,
}) {
  const [adding, setAdding] = useState(false);
  const [draft, setDraft] = useState('');
  const [refreshing, setRefreshing] = useState(false);
  const [feedback, setFeedback] = useState(null);

  // Suscripción reactiva: cuando el servidor termina de descubrir modelos nuevos, el desplegable se actualiza solo
  useSyncExternalStore(subscribeModelCatalog, getCatalogVersion, getCatalogVersion);

  useEffect(() => {
    ensureLiveCatalog();
  }, []);

  if (!hasModels(provider)) {
    return (
      <div>
        <label style={{ fontSize: 'var(--fs-secondary)', color: 'var(--muted)', display: 'block', marginBottom: '4px' }}>Modelo</label>
        <div style={{ ...field, color: 'var(--muted)' }}>No aplica (modo simulado)</div>
      </div>
    );
  }

  const models = modelsFor(provider, [value]);
  const defaultModel = defaultModelFor(provider);
  const entry = catalogEntryFor(provider);
  const removable = value && !isCatalogModel(provider, value);

  const confirmAdd = () => {
    const name = draft.trim();
    if (!name) return;
    addCustomModel(provider, name);
    onChange(name);
    setDraft('');
    setAdding(false);
  };

  const handleRefresh = async () => {
    if (refreshing || disabled || !canRefresh) return;
    setRefreshing(true);
    setFeedback(null);
    try {
      const res = await syncProviderModels({
        provider,
        force: true,
        apiKey: apiKey || null,
        baseUrl: baseUrl || null,
      });
      if (!res.ok) {
        setFeedback({ tone: 'bad', text: res.error });
      } else {
        const updated = res.data?.providers?.[provider];
        if (updated?.error) {
          setFeedback({ tone: 'bad', text: updated.error });
        } else if (updated?.note) {
          setFeedback({ tone: 'muted', text: updated.note });
        } else if (updated?.models?.length) {
          setFeedback({ tone: 'ok', text: `${updated.models.length} modelos actualizados.` });
        }
      }
    } finally {
      setRefreshing(false);
    }
  };

  const sourceTag = entry?.source && entry.source !== 'static' ? SOURCE_LABELS[entry.source] : null;
  const sourceTitle = entry?.updated_at
    ? `Catálogo ${SOURCE_LABELS[entry.source] || entry.source} · actualizado ${new Date(entry.updated_at).toLocaleTimeString('es-ES', { hour: '2-digit', minute: '2-digit' })}`
    : 'Actualizar modelos del proveedor en vivo';

  return (
    <div>
      <label style={{ fontSize: '11px', color: 'var(--muted)', display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '6px', marginBottom: '2px' }}>
        <span style={{ display: 'inline-flex', alignItems: 'center', gap: '5px' }}>
          <span>Modelo</span>
          {sourceTag && (
            <span
              title={sourceTitle}
              style={{
                fontSize: '9.5px',
                padding: '0 4px',
                borderRadius: '4px',
                border: '1px solid var(--line)',
                color: entry.source === 'live' ? 'var(--ok)' : 'var(--muted)',
              }}
            >
              {sourceTag}
            </span>
          )}
        </span>
        {!disabled && (
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: '8px' }}>
            {canRefresh && (
              <button
                type="button"
                onClick={handleRefresh}
                disabled={refreshing}
                title={sourceTitle}
                style={{ background: 'none', border: 'none', color: 'var(--muted)', fontSize: '11px', cursor: refreshing ? 'wait' : 'pointer', display: 'flex', alignItems: 'center', gap: '2px', padding: 0 }}
              >
                <RefreshCw size={10} className={refreshing ? 'spin' : ''} />
                {refreshing ? 'Actualizando…' : 'Actualizar'}
              </button>
            )}
            <button
              type="button"
              onClick={() => setAdding((v) => !v)}
              style={{ background: 'none', border: 'none', color: 'var(--accent)', fontSize: '11px', cursor: 'pointer', display: 'flex', alignItems: 'center', gap: '2px', padding: 0 }}
            >
              <Plus size={10} /> Añadir
            </button>
          </span>
        )}
      </label>
      <div style={{ display: 'flex', gap: '4px' }}>
        <select value={value || ''} onChange={(e) => onChange(e.target.value)} disabled={disabled} style={{ ...field, flex: 1, minWidth: 0 }}>
          <option value="">Predeterminado ({defaultModel})</option>
          {models.map((m) => (
            <option key={m} value={m}>
              {m}
              {isCatalogModel(provider, m) ? '' : ' (añadido)'}
            </option>
          ))}
        </select>
        {removable && !disabled && (
          <button
            type="button"
            title="Quitar este modelo de la lista"
            onClick={() => {
              removeCustomModel(provider, value);
              onChange('');
            }}
            style={{ background: 'var(--surface)', border: '1px solid var(--line)', borderRadius: '6px', color: 'var(--bad)', cursor: 'pointer', padding: '0 6px' }}
          >
            <Trash2 size={11} />
          </button>
        )}
      </div>
      {feedback && (
        <div
          style={{
            fontSize: '10.5px',
            marginTop: '3px',
            color: feedback.tone === 'bad' ? 'var(--bad)' : feedback.tone === 'ok' ? 'var(--ok)' : 'var(--muted)',
          }}
        >
          {feedback.text}
        </div>
      )}
      {adding && !disabled && (
        <div style={{ display: 'flex', gap: '4px', marginTop: '4px' }}>
          <input
            autoFocus
            type="text"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault();
                confirmAdd();
              }
              if (e.key === 'Escape') setAdding(false);
            }}
            placeholder="nombre exacto del modelo"
            style={{ ...field, flex: 1, minWidth: 0 }}
          />
          <button
            type="button"
            onClick={confirmAdd}
            disabled={!draft.trim()}
            style={{ background: draft.trim() ? 'var(--ok)' : 'var(--line)', border: '1px solid var(--ok)', borderRadius: '6px', color: 'var(--on-accent)', fontSize: '11px', padding: '0 8px', cursor: draft.trim() ? 'pointer' : 'not-allowed' }}
          >
            Añadir
          </button>
        </div>
      )}
    </div>
  );
}
