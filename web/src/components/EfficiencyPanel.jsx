import React, { useMemo } from 'react';
import { Download, RefreshCw } from 'lucide-react';
import {
  formatCostUsd,
  formatPct,
  formatTokens,
  levelLabel,
  summarizeReasoningEvents,
} from '../utils/reasoningTelemetry';

const cardStyle = {
  border: '1px solid var(--line)',
  borderRadius: 'var(--r-card)',
  padding: '10px 12px',
  background: 'var(--surface)',
};

const subTitle = {
  fontSize: 'var(--fs-label)',
  letterSpacing: '0.07em',
  textTransform: 'uppercase',
  color: 'var(--muted)',
  marginBottom: '6px',
};

function BucketCard({ title, bucket, accent }) {
  return (
    <div style={{ ...cardStyle, borderColor: accent && bucket.steps > 0 ? accent : 'var(--line)' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', gap: '8px', marginBottom: '6px' }}>
        <span style={{ fontWeight: 600, fontSize: 'var(--fs-secondary)' }}>{title}</span>
        <span style={{ fontFamily: 'var(--font-mono)', fontSize: 'var(--fs-code)', color: 'var(--muted)' }}>
          {bucket.steps} {bucket.steps === 1 ? 'paso' : 'pasos'}
        </span>
      </div>
      <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', fontSize: 'var(--fs-secondary)' }}>
        <div style={{ display: 'flex', justifyContent: 'space-between' }}>
          <span style={{ color: 'var(--muted)' }}>Coste / paso</span>
          <span style={{ fontFamily: 'var(--font-mono)' }}>{formatCostUsd(bucket.avg_cost_usd)}</span>
        </div>
        <div style={{ display: 'flex', justifyContent: 'space-between' }}>
          <span style={{ color: 'var(--muted)' }}>Coste total</span>
          <span style={{ fontFamily: 'var(--font-mono)' }}>{formatCostUsd(bucket.cost_usd)}</span>
        </div>
        <div style={{ display: 'flex', justifyContent: 'space-between' }}>
          <span style={{ color: 'var(--muted)' }}>Razon. / paso</span>
          <span style={{ fontFamily: 'var(--font-mono)' }}>{formatTokens(bucket.avg_reasoning_tokens)} tok</span>
        </div>
        <div style={{ display: 'flex', justifyContent: 'space-between' }}>
          <span style={{ color: 'var(--muted)' }}>Tokens / paso</span>
          <span style={{ fontFamily: 'var(--font-mono)' }}>{formatTokens(bucket.avg_total_tokens)} tok</span>
        </div>
        {bucket.avg_llm_ms > 0 && (
          <div style={{ display: 'flex', justifyContent: 'space-between' }}>
            <span style={{ color: 'var(--muted)' }}>Latencia media</span>
            <span style={{ fontFamily: 'var(--font-mono)' }}>{Math.round(bucket.avg_llm_ms)} ms</span>
          </div>
        )}
      </div>
    </div>
  );
}

/**
 * Pestaña «Eficiencia» del cajón (S1G-04): nivel de razonamiento, escaladas S1G-03, tokens reales
 * y comparativa de coste por paso con y sin escalada, con exportación completa de la sesión.
 */
export default function EfficiencyPanel({
  sessionId = null,
  events = [],
  contextStats = null,
  onExportSession,
  onRefreshStats,
}) {
  const telemetry = useMemo(
    () => summarizeReasoningEvents(events, contextStats?.reasoning_telemetry || null),
    [events, contextStats]
  );

  const totals = telemetry.totals || {};
  const normal = telemetry.by_escalation?.normal || { steps: 0 };
  const escalated = telemetry.by_escalation?.escalated || { steps: 0 };
  const steps = telemetry.steps || [];
  const ctxMetrics = contextStats?.context_metrics || null;
  const cacheRatio = totals.prompt_tokens > 0 ? totals.cached_tokens / totals.prompt_tokens : 0;
  const canExport = Boolean(sessionId && sessionId !== 'ready' && onExportSession);

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '16px', minHeight: 0 }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '8px', flexWrap: 'wrap' }}>
        <span style={{ fontSize: 'var(--fs-secondary)', color: 'var(--muted)' }}>
          Telemetría de razonamiento y coste por paso
        </span>
        <div style={{ display: 'inline-flex', gap: '6px' }}>
          {onRefreshStats && sessionId && sessionId !== 'ready' && (
            <button
              type="button"
              className="btn-icon"
              onClick={() => onRefreshStats(sessionId)}
              title="Actualizar métricas del servidor"
              aria-label="Actualizar métricas del servidor"
            >
              <RefreshCw size={14} />
            </button>
          )}
          {canExport && (
            <button
              type="button"
              className="btn btn-secondary"
              style={{ padding: '4px 10px', fontSize: 'var(--fs-secondary)' }}
              onClick={() => onExportSession(sessionId)}
              title="Exportar sesión completa en JSON (incluye telemetría de razonamiento)"
            >
              <Download size={13} />
              Exportar JSON
            </button>
          )}
        </div>
      </div>

      {/* KPIs agregados de la sesión */}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(2, minmax(0, 1fr))', gap: '8px' }}>
        <div style={cardStyle}>
          <div style={{ fontSize: 'var(--fs-label)', color: 'var(--muted)' }}>Tokens totales</div>
          <div style={{ fontFamily: 'var(--font-mono)', fontSize: '15px', fontWeight: 600 }}>
            {formatTokens(totals.total_tokens || 0)}
          </div>
          <div style={{ fontSize: 'var(--fs-label)', color: 'var(--muted)' }}>
            Caché {formatPct(cacheRatio)} ({formatTokens(totals.cached_tokens || 0)})
          </div>
        </div>
        <div style={cardStyle}>
          <div style={{ fontSize: 'var(--fs-label)', color: 'var(--muted)' }}>Razonamiento</div>
          <div style={{ fontFamily: 'var(--font-mono)', fontSize: '15px', fontWeight: 600 }}>
            {formatTokens(totals.reasoning_tokens || 0)}
          </div>
          <div style={{ fontSize: 'var(--fs-label)', color: 'var(--muted)' }}>
            {formatPct(totals.reasoning_output_ratio || 0)} de la salida
          </div>
        </div>
        <div style={cardStyle}>
          <div style={{ fontSize: 'var(--fs-label)', color: 'var(--muted)' }}>Coste sesión</div>
          <div style={{ fontFamily: 'var(--font-mono)', fontSize: '15px', fontWeight: 600 }}>
            {formatCostUsd(totals.cost_usd)}
          </div>
          <div style={{ fontSize: 'var(--fs-label)', color: 'var(--muted)' }}>
            Razon.: {formatCostUsd(totals.reasoning_cost_usd)}
          </div>
        </div>
        <div style={cardStyle}>
          <div style={{ fontSize: 'var(--fs-label)', color: 'var(--muted)' }}>Escaladas S1G-03</div>
          <div style={{ fontFamily: 'var(--font-mono)', fontSize: '15px', fontWeight: 600, color: telemetry.escalations_count > 0 ? 'var(--accent)' : 'var(--text)' }}>
            {telemetry.escalations_count || 0}
          </div>
          <div style={{ fontSize: 'var(--fs-label)', color: 'var(--muted)' }}>
            {telemetry.escalated_steps_count || 0} {telemetry.escalated_steps_count === 1 ? 'paso escalado' : 'pasos escalados'}
          </div>
        </div>
      </div>

      {/* Comparativa por paso: sin escalada vs con escalada */}
      <div>
        <div style={subTitle}>Coste por paso · sin escalada vs con escalada</div>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(2, minmax(0, 1fr))', gap: '8px' }}>
          <BucketCard title="Sin escalada" bucket={normal} />
          <BucketCard title="Con escalada" bucket={escalated} accent="var(--accent)" />
        </div>
      </div>

      {/* Desglose paso a paso */}
      <div>
        <div style={subTitle}>Desglose por paso ({steps.length})</div>
        {steps.length === 0 ? (
          <p style={{ color: 'var(--muted)', fontSize: 'var(--fs-secondary)', lineHeight: 1.5 }}>
            Aún no hay pasos con contabilidad de tokens en esta sesión. Aparecerán en tiempo real conforme el modelo genere cada turno.
          </p>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column' }}>
            {steps.map((s, idx) => (
              <div
                key={`${s.step ?? idx}-${s.sequence ?? idx}`}
                style={{
                  padding: '8px 0',
                  borderBottom: '1px solid var(--line)',
                  display: 'flex',
                  flexDirection: 'column',
                  gap: '3px',
                  fontSize: 'var(--fs-secondary)',
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '8px' }}>
                  <span style={{ display: 'inline-flex', alignItems: 'center', gap: '6px' }}>
                    <span style={{ fontFamily: 'var(--font-mono)', fontWeight: 600 }}>Paso {s.step ?? idx + 1}</span>
                    <span style={{ color: 'var(--muted)' }}>{levelLabel(s.reasoning_level)}</span>
                    {s.escalated && (
                      <span
                        style={{
                          fontSize: 'var(--fs-label)',
                          color: 'var(--accent)',
                          border: '1px solid var(--accent)',
                          borderRadius: '99px',
                          padding: '0 6px',
                        }}
                      >
                        Escalada
                      </span>
                    )}
                  </span>
                  <span style={{ fontFamily: 'var(--font-mono)', fontSize: 'var(--fs-code)' }}>
                    {formatCostUsd(s.cost_usd)}
                  </span>
                </div>
                <div style={{ display: 'flex', justifyContent: 'space-between', gap: '8px', fontFamily: 'var(--font-mono)', fontSize: 'var(--fs-code)', color: 'var(--muted)' }}>
                  <span>
                    razon {formatTokens(s.reasoning_tokens || 0)} / sal {formatTokens(s.output_tokens || 0)} · ent {formatTokens(s.prompt_tokens || 0)}
                    {s.cached_tokens > 0 ? ` (caché ${formatTokens(s.cached_tokens)})` : ''}
                  </span>
                  {typeof s.llm_ms === 'number' && <span>{Math.round(s.llm_ms)} ms</span>}
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Resumen global de caché del servidor (si está disponible) */}
      {ctxMetrics && (
        <div style={{ borderTop: '1px solid var(--line)', paddingTop: '10px' }}>
          <div style={subTitle}>Caché de contexto (servidor)</div>
          <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 'var(--fs-secondary)', padding: '4px 0' }}>
            <span style={{ color: 'var(--muted)' }}>Aciertos de caché L1/L2</span>
            <span style={{ fontFamily: 'var(--font-mono)' }}>{formatPct(ctxMetrics.context_cache_hit_rate || 0)}</span>
          </div>
          <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 'var(--fs-secondary)', padding: '4px 0' }}>
            <span style={{ color: 'var(--muted)' }}>Tokens facturados acumulados</span>
            <span style={{ fontFamily: 'var(--font-mono)' }}>{formatTokens(ctxMetrics.actual_billed_tokens || 0)}</span>
          </div>
        </div>
      )}
    </div>
  );
}
