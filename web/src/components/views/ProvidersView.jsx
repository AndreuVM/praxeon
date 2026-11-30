import React, { useState, useEffect, useSyncExternalStore } from 'react';
import {
  Cpu,
  CheckCircle2,
  AlertCircle,
  RefreshCw,
  Server,
  Cloud,
} from 'lucide-react';
import * as api from '../../services/api';
import {
  BUILTIN_MODELS,
  catalogEntryFor,
  ensureLiveCatalog,
  getCatalogVersion,
  subscribeModelCatalog,
  syncProviderModels,
} from '../../utils/modelCatalog';
import { ViewPage, ViewHeader, Chip } from '../ui';
import CascadeEditor from './CascadeEditor';

const SOURCE_META = {
  live: { label: 'En vivo', tone: 'ok' },
  cache: { label: 'Caché', tone: 'neutral' },
  static: { label: 'Integrado', tone: 'neutral' },
};

export default function ProvidersView() {
  const [healthStatus, setHealthStatus] = useState(null);
  const [testingEndpoint, setTestingEndpoint] = useState(false);
  const [refreshingProvider, setRefreshingProvider] = useState('');
  const [testResult, setTestResult] = useState(null);
  const [dynamicProviders, setDynamicProviders] = useState(null);

  useSyncExternalStore(subscribeModelCatalog, getCatalogVersion, getCatalogVersion);

  const checkHealth = async ({ refreshModels = true } = {}) => {
    setTestingEndpoint(true);
    const start = performance.now();
    try {
      if (refreshModels) {
        await syncProviderModels({ force: true });
      }
      const [res, provs] = await Promise.all([api.fetchHealth(), api.fetchProviders()]);
      const elapsed = Math.round(performance.now() - start);
      setHealthStatus({ ...res, latency: elapsed });
      if (provs?.data) {
        setDynamicProviders(provs.data);
      }
      setTestResult({
        success: res && (!res.data || res.data.status !== 'offline'),
        message: refreshModels
          ? `Servidor PRAXEON activo (${elapsed}ms) — Telemetría y modelos actualizados en vivo`
          : `Servidor PRAXEON activo (${elapsed}ms) — Catálogo de proveedores sincronizado`,
      });
    } catch (err) {
      setTestResult({
        success: false,
        message: `Fallo de conexión: ${err.message}`,
      });
    } finally {
      setTestingEndpoint(false);
    }
  };

  const handleRefreshOne = async (providerId) => {
    if (refreshingProvider) return;
    setRefreshingProvider(providerId);
    try {
      const res = await syncProviderModels({ provider: providerId, force: true });
      const provs = await api.fetchProviders();
      if (provs?.data) setDynamicProviders(provs.data);
      const updated = res.data?.providers?.[providerId];
      if (!res.ok) {
        setTestResult({ success: false, message: `${providerId}: ${res.error}` });
      } else if (updated?.error) {
        setTestResult({ success: false, message: `${providerId}: ${updated.error}` });
      } else if (updated?.note) {
        setTestResult({ success: true, message: `${providerId}: ${updated.note}` });
      } else {
        setTestResult({
          success: true,
          message: `Catálogo de ${providerId} actualizado (${updated?.models?.length || 0} modelos detectados).`,
        });
      }
    } finally {
      setRefreshingProvider('');
    }
  };

  useEffect(() => {
    let mounted = true;
    (async () => {
      const start = performance.now();
      try {
        ensureLiveCatalog();
        const [res, provs] = await Promise.all([api.fetchHealth(), api.fetchProviders()]);
        const elapsed = Math.round(performance.now() - start);
        if (mounted) {
          setHealthStatus({ ...res, latency: elapsed });
          if (provs?.data) {
            setDynamicProviders(provs.data);
          }
          setTestResult({
            success: res && (!res.data || res.data.status !== 'offline'),
            message: `Servidor PRAXEON activo (${elapsed}ms)`,
          });
        }
      } catch (err) {
        if (mounted) {
          setTestResult({
            success: false,
            message: `Fallo de conexión: ${err.message}`,
          });
        }
      }
    })();
    return () => {
      mounted = false;
    };
  }, []);

  const decisionProviders = dynamicProviders?.decision_providers || [
    {
      provider_id: 'laya',
      name: 'LAYA System-1',
      model_id: 'laya-v1',
      version: '0.3.0',
      backend: 'local',
      supported_backends: ['local', 'api'],
      description: 'Evaluación semántica ultrarrápida in-process sin latencia de red',
      available: true,
      average_latency_display: 'N/A',
      fallbacks: ['mock', 'replay'],
    },
    {
      provider_id: 'typesafe',
      name: 'TypeSafe AI (Legacy)',
      model_id: 'typesafe-v1',
      version: '0.7.0',
      backend: 'api',
      supported_backends: ['api'],
      description: 'Adaptador de compatibilidad histórica y supervisión remota',
      available: true,
      average_latency_display: 'N/A',
      fallbacks: ['mock', 'replay'],
    },
    {
      provider_id: 'replay',
      name: 'Proveedor de reproducción',
      model_id: 'replay-v1',
      version: '1.0.0',
      backend: 'local',
      supported_backends: ['local'],
      description: 'Ejecución determinista para benchmarks científicos reproducibles',
      available: true,
      average_latency_display: 'N/A',
      fallbacks: ['mock'],
    },
    {
      provider_id: 'mock',
      name: 'Proveedor simulado',
      model_id: 'mock-v1',
      version: '1.0.0',
      backend: 'local',
      supported_backends: ['local'],
      description: 'Supervisor de tests unitarios y CI/CD',
      available: true,
      average_latency_display: 'N/A',
      fallbacks: [],
    },
  ];

  const inferenceEngines = dynamicProviders?.llm_providers || [
    { provider_id: 'simulator', name: 'Simulador Determinista PRAXEON', default_model: 'simulator-agent', type: 'offline', auto_refresh_supported: false },
    { provider_id: 'ollama', name: 'Ollama (inferencia local)', default_model: 'qwen2.5-coder:7b', type: 'local', auto_refresh_supported: true },
    { provider_id: 'groq', name: 'Groq Cloud Inference', default_model: 'llama-3.3-70b-versatile', type: 'cloud', auto_refresh_supported: true },
    { provider_id: 'gemini', name: 'Google Gemini', default_model: 'gemini-3.8-flash', type: 'cloud', auto_refresh_supported: true },
    { provider_id: 'openai', name: 'OpenAI', default_model: 'gpt-4o-mini', type: 'cloud', auto_refresh_supported: true },
    { provider_id: 'anthropic', name: 'Anthropic Claude (API)', default_model: 'claude-sonnet-5-5', type: 'cloud', auto_refresh_supported: true },
    { provider_id: 'claude_cli', name: 'Claude CLI (suscripción)', default_model: 'sonnet', type: 'local', auto_refresh_supported: true },
    { provider_id: 'agy', name: 'Antigravity CLI (agy)', default_model: 'gemini-3.8-flash-medium', type: 'local', auto_refresh_supported: true },
    { provider_id: 'openrouter', name: 'OpenRouter Cloud', default_model: 'qwen/qwen-2.5-coder-32b-instruct:free', type: 'cloud', auto_refresh_supported: true },
  ];

  const TYPE_LABEL = { local: 'Local', offline: 'Sin conexión', cloud: 'Nube' };
  const sectionTitle = { fontSize: 'var(--fs-chat)', fontWeight: 600, marginBottom: '12px' };
  const miniLabel = { fontSize: 'var(--fs-label)', color: 'var(--muted)', display: 'block' };

  return (
    <ViewPage>
      <ViewHeader
        title="Proveedores"
        description="Supervisores y motores de inferencia disponibles. Los catálogos de modelos se actualizan automáticamente en segundo plano desde cada CLI o API configurada."
        actions={
          <button onClick={() => checkHealth({ refreshModels: true })} disabled={testingEndpoint} className="btn btn-secondary">
            <RefreshCw size={13} className={testingEndpoint ? 'spin' : ''} />
            Actualizar telemetría y modelos
          </button>
        }
      />

      {testResult && (
        <div
          role="status"
          style={{
            padding: '10px 14px',
            borderRadius: 'var(--r-ui)',
            border: `1px solid ${testResult.success ? 'color-mix(in srgb, var(--ok) 40%, transparent)' : 'var(--bad)'}`,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: '12px',
            flexWrap: 'wrap',
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: '8px', color: testResult.success ? 'var(--ok)' : 'var(--bad)' }}>
            {testResult.success ? <CheckCircle2 size={15} /> : <AlertCircle size={15} />}
            <span>{testResult.message}</span>
          </div>
          {healthStatus?.latency && (
            <span style={{ fontSize: 'var(--fs-code)', color: 'var(--muted)', fontFamily: 'var(--font-mono)' }}>Latencia (RTT): {healthStatus.latency} ms</span>
          )}
        </div>
      )}

      <section>
        <h2 style={sectionTitle}>Supervisores registrados (sistema 1)</h2>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(340px, 1fr))', gap: '14px' }}>
          {decisionProviders.map((s) => (
            <div key={s.provider_id} style={{ background: 'var(--surface)', borderRadius: 'var(--r-card)', border: '1px solid var(--line)', padding: '18px', display: 'flex', flexDirection: 'column', gap: '14px' }}>
              <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: '10px' }}>
                <div style={{ minWidth: 0 }}>
                  <h3 style={{ fontSize: 'var(--fs-ui)', fontWeight: 600 }}>{s.name} {s.version ? `(v${s.version})` : ''}</h3>
                  <span style={{ fontSize: 'var(--fs-secondary)', color: 'var(--muted)' }}>
                    Modelo: <code>{s.model_id}</code> · Motor: <code>{s.backend}</code>
                  </span>
                </div>
                <Chip tone={s.available ? 'ok' : 'bad'}>{s.available ? 'Operativo' : 'No instalado'}</Chip>
              </div>

              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: '8px', borderTop: '1px solid var(--line)', borderBottom: '1px solid var(--line)', padding: '10px 0' }}>
                <div>
                  <span style={miniLabel}>Latencia observada</span>
                  <span style={{ fontFamily: 'var(--font-mono)', fontSize: 'var(--fs-code)' }}>{s.average_latency_display || 'N/D'}</span>
                </div>
                <div>
                  <span style={miniLabel}>Respaldos</span>
                  <span style={{ fontSize: 'var(--fs-secondary)' }}>{s.fallbacks && s.fallbacks.length > 0 ? s.fallbacks.join(', ') : 'Ninguno'}</span>
                </div>
                <div>
                  <span style={miniLabel}>Motores</span>
                  <span style={{ fontSize: 'var(--fs-secondary)' }}>{s.supported_backends && s.supported_backends.length > 0 ? s.supported_backends.join(', ') : s.backend}</span>
                </div>
              </div>

              {s.description && <p style={{ color: 'var(--muted)', lineHeight: 1.4 }}>{s.description}</p>}
            </div>
          ))}
        </div>
      </section>

      <CascadeEditor decisionProviders={dynamicProviders?.decision_providers} />

      <section>
        <h2 style={sectionTitle}>Motores de inferencia para agentes</h2>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(300px, 1fr))', gap: '14px' }}>
          {inferenceEngines.map((eng) => {
            const liveEntry = catalogEntryFor(eng.provider_id);
            const models =
              (liveEntry?.models?.length ? liveEntry.models : null) ||
              (eng.models?.length ? eng.models : null) ||
              BUILTIN_MODELS[eng.provider_id] ||
              [];
            const source = liveEntry?.source || eng.models_source || 'static';
            const updatedAt = liveEntry?.updated_at || eng.models_updated_at || null;
            const defaultModel = liveEntry?.default_model || eng.default_model;
            const canAuto = eng.provider_id !== 'simulator' && eng.auto_refresh_supported !== false;
            const sourceInfo = SOURCE_META[source] || SOURCE_META.static;
            const preview = models.slice(0, 4);
            const extraCount = Math.max(0, models.length - preview.length);
            const isBusy = refreshingProvider === eng.provider_id;

            return (
              <div key={eng.provider_id} style={{ background: 'var(--surface)', borderRadius: 'var(--r-card)', border: '1px solid var(--line)', padding: '16px 18px', display: 'flex', flexDirection: 'column', gap: '10px' }}>
                <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: '10px' }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: '10px', minWidth: 0 }}>
                    <span style={{ color: 'var(--muted)', display: 'grid', placeItems: 'center' }}>
                      {eng.type === 'local' ? <Server size={18} strokeWidth={1.6} /> : eng.type === 'offline' ? <Cpu size={18} strokeWidth={1.6} /> : <Cloud size={18} strokeWidth={1.6} />}
                    </span>
                    <div style={{ minWidth: 0 }}>
                      <h3 style={{ fontSize: 'var(--fs-ui)', fontWeight: 600 }}>{eng.name}</h3>
                      <span style={{ fontSize: 'var(--fs-secondary)', color: 'var(--muted)' }}>
                        Por defecto: <code>{defaultModel}</code>
                      </span>
                    </div>
                  </div>
                  {canAuto && <Chip tone={sourceInfo.tone}>{sourceInfo.label}</Chip>}
                </div>

                {preview.length > 0 && (
                  <div style={{ display: 'flex', flexWrap: 'wrap', gap: '5px' }}>
                    {preview.map((m) => (
                      <span
                        key={m}
                        style={{
                          fontSize: '10.5px',
                          fontFamily: 'var(--font-mono)',
                          color: 'var(--text)',
                          background: 'var(--bg)',
                          border: '1px solid var(--line)',
                          borderRadius: '5px',
                          padding: '1px 6px',
                        }}
                      >
                        {m}
                      </span>
                    ))}
                    {extraCount > 0 && (
                      <span style={{ fontSize: '10.5px', color: 'var(--muted)', alignSelf: 'center' }}>
                        +{extraCount} más
                      </span>
                    )}
                  </div>
                )}

                {liveEntry?.note && (
                  <div style={{ fontSize: '11px', color: 'var(--muted)' }}>{liveEntry.note}</div>
                )}

                <div style={{ borderTop: '1px solid var(--line)', paddingTop: '10px', display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '8px', fontSize: 'var(--fs-secondary)', color: 'var(--muted)' }}>
                  <span>
                    {TYPE_LABEL[eng.type] || (eng.type ? eng.type : 'Nube')}
                    {models.length > 0 ? ` · ${models.length} modelos` : ''}
                    {updatedAt ? ` · ${new Date(updatedAt).toLocaleTimeString('es-ES', { hour: '2-digit', minute: '2-digit' })}` : ''}
                  </span>
                  {canAuto ? (
                    <button
                      type="button"
                      onClick={() => handleRefreshOne(eng.provider_id)}
                      disabled={Boolean(refreshingProvider) || testingEndpoint}
                      className="btn btn-secondary"
                      style={{ padding: '3px 8px', fontSize: '11px' }}
                    >
                      <RefreshCw size={11} className={isBusy ? 'spin' : ''} />
                      {isBusy ? 'Buscando…' : 'Actualizar'}
                    </button>
                  ) : (
                    <span style={{ fontFamily: 'var(--font-mono)', fontSize: 'var(--fs-code)' }}>{eng.provider_id}</span>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      </section>
    </ViewPage>
  );
}
