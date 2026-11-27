// Agregación pura de telemetría de razonamiento por paso para el panel de eficiencia y la exportación (S1G-04).

const LEVEL_LABELS = {
  off: 'Sin razonamiento',
  low: 'Bajo',
  medium: 'Medio',
  high: 'Alto',
  default: 'Por defecto',
};

export function levelLabel(level) {
  const key = String(level || 'default').toLowerCase();
  return LEVEL_LABELS[key] || key;
}

export function formatTokens(n) {
  const value = Number(n);
  if (!Number.isFinite(value)) return '—';
  return Math.round(value).toLocaleString('es-ES');
}

export function formatCostUsd(usd) {
  if (usd === null || usd === undefined || !Number.isFinite(Number(usd))) return '—';
  const v = Number(usd);
  if (v === 0) return '$0,00';
  if (v < 0.01) return `$${v.toFixed(4)}`;
  return `$${v.toFixed(3)}`;
}

export function formatPct(ratio) {
  const v = Number(ratio);
  if (!Number.isFinite(v)) return '0%';
  return `${Math.round(v * 100)}%`;
}

function summarizeBucket(steps) {
  const count = steps.length;
  const totalTokens = steps.reduce((acc, s) => acc + Number(s.total_tokens || (Number(s.prompt_tokens || 0) + Number(s.output_tokens || 0))), 0);
  const outputTokens = steps.reduce((acc, s) => acc + Number(s.output_tokens || 0), 0);
  const reasoningTokens = steps.reduce((acc, s) => acc + Number(s.reasoning_tokens || 0), 0);
  const billedTokens = steps.reduce((acc, s) => acc + Number(s.billed_tokens || 0), 0);
  const costVals = steps.map((s) => s.cost_usd).filter((c) => typeof c === 'number' && Number.isFinite(c));
  const rCostVals = steps.map((s) => s.reasoning_cost_usd).filter((c) => typeof c === 'number' && Number.isFinite(c));
  const msVals = steps.map((s) => s.llm_ms).filter((m) => typeof m === 'number' && Number.isFinite(m));
  return {
    steps: count,
    total_tokens: totalTokens,
    avg_total_tokens: count ? Math.round((totalTokens / count) * 10) / 10 : 0,
    output_tokens: outputTokens,
    reasoning_tokens: reasoningTokens,
    avg_reasoning_tokens: count ? Math.round((reasoningTokens / count) * 10) / 10 : 0,
    reasoning_output_ratio: outputTokens > 0 ? reasoningTokens / outputTokens : 0,
    billed_tokens: billedTokens,
    avg_billed_tokens: count ? Math.round((billedTokens / count) * 10) / 10 : 0,
    cost_usd: costVals.length ? Math.round(costVals.reduce((a, b) => a + b, 0) * 1e6) / 1e6 : null,
    avg_cost_usd: costVals.length ? Math.round((costVals.reduce((a, b) => a + b, 0) / costVals.length) * 1e6) / 1e6 : null,
    reasoning_cost_usd: rCostVals.length ? Math.round(rCostVals.reduce((a, b) => a + b, 0) * 1e6) / 1e6 : null,
    avg_llm_ms: msVals.length ? Math.round((msVals.reduce((a, b) => a + b, 0) / msVals.length) * 10) / 10 : 0,
  };
}

/**
 * Construye el resumen de telemetría por paso combinando eventos WebSocket en vivo y el snapshot del servidor.
 * Acepta eventos en cualquier orden (el estado del frontend los guarda más recientes primero).
 */
export function summarizeReasoningEvents(events = [], serverTelemetry = null) {
  const ordered = [...(events || [])].sort((a, b) => Number(a.seq ?? a.sequence ?? 0) - Number(b.seq ?? b.sequence ?? 0));
  const liveSteps = [];
  const liveEscalations = [];
  for (const ev of ordered) {
    const type = ev?.type || ev?.event_type || '';
    const payload = ev?.payload && typeof ev.payload === 'object' ? ev.payload : null;
    if (!payload) continue;
    const seq = ev.seq ?? ev.sequence ?? null;
    if (type === 'reasoning.recorded') {
      liveSteps.push({ ...payload, sequence: payload.sequence ?? seq });
    } else if (type === 'reasoning.escalated') {
      liveEscalations.push({ ...payload, sequence: payload.sequence ?? seq });
    }
  }

  const serverSteps = Array.isArray(serverTelemetry?.steps) ? serverTelemetry.steps : [];
  if (serverSteps.length > liveSteps.length) {
    return serverTelemetry;
  }

  const escalations = liveEscalations.length >= (serverTelemetry?.escalations?.length || 0)
    ? liveEscalations
    : (serverTelemetry?.escalations || []);
  const normal = liveSteps.filter((s) => !s.escalated);
  const escalated = liveSteps.filter((s) => Boolean(s.escalated));
  const promptTotal = liveSteps.reduce((acc, s) => acc + Number(s.prompt_tokens || 0), 0);
  const cachedTotal = liveSteps.reduce((acc, s) => acc + Number(s.cached_tokens || 0), 0);
  const outputTotal = liveSteps.reduce((acc, s) => acc + Number(s.output_tokens || 0), 0);
  const reasoningTotal = liveSteps.reduce((acc, s) => acc + Number(s.reasoning_tokens || 0), 0);
  const billedTotal = liveSteps.reduce((acc, s) => acc + Number(s.billed_tokens || 0), 0);
  const costVals = liveSteps.map((s) => s.cost_usd).filter((c) => typeof c === 'number' && Number.isFinite(c));
  const rCostVals = liveSteps.map((s) => s.reasoning_cost_usd).filter((c) => typeof c === 'number' && Number.isFinite(c));
  const llmMsTotal = Math.round(liveSteps.reduce((acc, s) => acc + Number(s.llm_ms || 0), 0) * 10) / 10;

  return {
    steps_count: liveSteps.length,
    non_escalated_steps_count: normal.length,
    escalated_steps_count: escalated.length,
    escalations_count: escalations.length,
    totals: {
      prompt_tokens: promptTotal,
      cached_tokens: cachedTotal,
      output_tokens: outputTotal,
      reasoning_tokens: reasoningTotal,
      total_tokens: promptTotal + outputTotal,
      billed_tokens: billedTotal,
      reasoning_output_ratio: outputTotal > 0 ? reasoningTotal / outputTotal : 0,
      cost_usd: costVals.length ? Math.round(costVals.reduce((a, b) => a + b, 0) * 1e6) / 1e6 : null,
      reasoning_cost_usd: rCostVals.length ? Math.round(rCostVals.reduce((a, b) => a + b, 0) * 1e6) / 1e6 : null,
      llm_ms: llmMsTotal,
    },
    by_escalation: {
      normal: summarizeBucket(normal),
      escalated: summarizeBucket(escalated),
    },
    escalations,
    steps: liveSteps,
  };
}

export function downloadJsonFile(filename, data) {
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  try {
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
  } finally {
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
}
