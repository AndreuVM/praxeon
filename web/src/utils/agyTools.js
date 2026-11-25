// Herramientas propias de agy que el usuario activa a mano (FE-015, FE-016). Lógica pura de la configuración de misión.
//
// Lo activado lo ejecuta agy por su cuenta, SIN la política, el supervisor ni el sandbox de PRAXEON, así que cada grupo exige una
// confirmación explícita, y los de riesgo crítico exigen además una segunda confirmación al iniciar la misión (como Full Access).
// Ni las herramientas ni las confirmaciones se guardan: viven solo en la configuración en memoria del panel.

export const isAgy = (provider) => ['agy', 'antigravity'].includes(String(provider || '').toLowerCase());

const uniq = (list) => [...new Set((Array.isArray(list) ? list : []).filter((x) => typeof x === 'string' && x))];

/** Lo elegido en la configuración: `tools` (activadas), `ack` (confirmadas de ellas) y `pending` (activadas sin confirmar). Solo con agy. */
export function agySelection(config) {
  if (!isAgy(config?.llmProvider)) return { tools: [], ack: [], pending: [] };
  const tools = uniq(config.agyTools);
  const acked = new Set(uniq(config.agyToolsAck));
  return { tools, ack: tools.filter((t) => acked.has(t)), pending: tools.filter((t) => !acked.has(t)) };
}

/** Activar un grupo lo deja SIN confirmar; desactivarlo quita también su confirmación. */
export function toggleGroup(config, id, on) {
  const tools = uniq(config?.agyTools).filter((t) => t !== id);
  const ack = uniq(config?.agyToolsAck).filter((t) => t !== id);
  const nextTools = on ? [...tools, id] : tools;
  return {
    agyTools: nextTools,
    agyToolsAck: ack,
    ...(ack.length === 0 ? { agyToolsConfirmedAt: null } : {}),
  };
}

/** Confirmar (o retirar la confirmación de) un grupo ya activado. Registra cuándo se confirmó en la configuración. */
export function confirmGroup(config, id, ok, when = null) {
  const tools = uniq(config?.agyTools);
  if (!tools.includes(id)) return { agyToolsAck: uniq(config?.agyToolsAck) };
  const ack = uniq(config?.agyToolsAck).filter((t) => t !== id);
  const nextAck = ok ? [...ack, id] : ack;
  return {
    agyToolsAck: nextAck,
    agyToolsConfirmedAt: nextAck.length > 0 ? (when || config?.agyToolsConfirmedAt || new Date().toISOString()) : null,
  };
}

/** Grupos críticos ya confirmados en la configuración que exigen segunda confirmación al iniciar la misión. */
export function criticalSelected(selection, catalog = []) {
  if (!selection || selection.ack.length === 0) return [];
  const byId = new Map((Array.isArray(catalog) ? catalog : []).map((g) => [g.id, g]));
  return selection.ack
    .map((id) => byId.get(id))
    .filter((g) => g && (g.risk === 'critico' || g.requires_double_confirmation));
}

/** Texto del diálogo de segunda confirmación al iniciar una misión con herramientas críticas de agy. */
export function criticalConfirmationPrompt(critGroups) {
  const names = critGroups.map((g) => `• ${g.title}${g.unblinded ? ' (sin comprobación de rutas/destinos)' : ''}`).join('\n');
  return (
    'Vas a iniciar una misión activando herramientas CRÍTICAS propias de agy:\n\n' +
    `${names}\n\n` +
    'Estas herramientas las ejecuta agy directamente por su cuenta: NO pasan por la política, el supervisor ni los recibos de PRAXEON. ' +
    'Ambas confirmaciones quedarán registradas en el log de eventos de la sesión. ¿Confirmas iniciar la misión?'
  );
}

/** Aviso bajo el cuadro de mensaje: si hay herramientas activadas sin confirmar, no se envía. `null` si no hay nada que decir. */
export function agyNotice(selection, catalog = []) {
  if (!selection || selection.tools.length === 0) return null;
  const title = (id) => catalog.find((g) => g.id === id)?.title || id;
  if (selection.pending.length > 0) {
    return {
      level: 'error',
      blocked: true,
      message: `Confirma o desmarca las herramientas de agy: ${selection.pending.map(title).join(', ')}. Las ejecuta agy por su cuenta, sin la política de PRAXEON.`,
    };
  }
  const crit = criticalSelected(selection, catalog);
  if (crit.length > 0) {
    return {
      level: 'critical',
      blocked: false,
      message: `Herramientas críticas de agy activadas (${selection.ack.map(title).join(', ')}): las ejecuta agy sin pasar por la política, el supervisor ni el sandbox de PRAXEON. Al enviar se pedirá una segunda confirmación.`,
    };
  }
  return {
    level: 'warn',
    blocked: false,
    message: `Herramientas de agy activadas (${selection.ack.map(title).join(', ')}): las ejecuta agy sin pasar por la política, el supervisor ni el sandbox de PRAXEON.`,
  };
}

/** Campos de la petición de misión. Solo se mandan los grupos confirmados (el servidor exige además la segunda confirmación en críticos). */
export function missionFields(config, opts = {}) {
  const sel = agySelection(config);
  if (sel.ack.length === 0) return {};
  const out = { agy_tools: sel.ack, agy_tools_ack: sel.ack };
  if (config?.agyToolsConfirmedAt) out.agy_tools_config_confirmed_at = String(config.agyToolsConfirmedAt);
  if (opts?.criticalConfirmed) {
    out.agy_tools_critical_confirmed = true;
    if (opts.launchConfirmedAt) out.agy_tools_launch_confirmed_at = String(opts.launchConfirmedAt);
  }
  return out;
}

/** La configuración que se copia a otros paneles o se recuerda: sin herramientas de agy ni confirmaciones. */
export function withoutAgyTools(config) {
  if (!config || typeof config !== 'object') return config;
  // eslint-disable-next-line no-unused-vars
  const { agyTools, agyToolsAck, agyToolsConfirmedAt, ...rest } = config;
  return rest;
}

/**
 * Aviso cuando el modelo elegido de agy es de los lentos. Medido con el agy real (3 turnos con el proveedor de PRAXEON): los de esfuerzo bajo o medio de
 * Gemini 3.8 y los de Claude/GPT-OSS responden en 2-5 s por turno; los «xhigh»/«high» y las familias argon/carbon tardan 6-20 s.
 * `null` si el modelo es rápido o desconocido.
 */
export function slowModelNotice(model) {
  const m = String(model || '').trim().toLowerCase();
  if (!m) return null;
  if (!/(xhigh|-high$|argon|carbon)/.test(m)) return null;
  return `«${m}» piensa más y suele tardar 3-5 veces más por paso (6-20 s frente a 2-5 s). Para ir rápido usa gemini-3.8-flash-medium, gemini-3.8-flash-low o gemini-4-hydrogen-low.`;
}

/** Imágenes que ha generado el modelo, a partir de los eventos `agy.image_generated` (las rutas son del workspace). */
export function imageFromEvent(payload) {
  const rel = payload?.rel_path;
  if (typeof rel !== 'string' || !rel.startsWith('.praxeon/generated/') || rel.includes('..')) return null;
  return { rel_path: rel, name: String(payload.name || rel.split('/').pop()), width: Number(payload.width) || 0, height: Number(payload.height) || 0 };
}
