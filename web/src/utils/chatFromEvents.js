// Estado del chat (razonamiento, hitos, agente en control, respuesta final) derivado del flujo de eventos de una sesión.
// Lo usa el chat en vivo y también la reconstrucción de sesiones antiguas que se vuelven a abrir.


// Textos de relleno del motor y fragmentos del prompt interno: no son razonamiento del modelo y no se muestran al usuario.
const BOILERPLATE = [
  /^Paso \d+ generado por /i,
  /^Paso inicial de inspección/i,
  /^Conclusión directa emitida/i,
  /^Respuesta directa emitida/i,
  /^El modelo emitió una herramienta no especificada/i,
  /^Paso de contingencia/i,
  /^\[?DEGRADED_MODE/i,
  /===\s*OBJETIVO GLOBAL/i,
];

/** Razonamiento legible del paso: sin prefijo «Thought:» ni texto de relleno; cadena vacía si no hay nada que mostrar. */
export function cleanThought(raw) {
  let t = String(raw || "").trim().replace(/^thought\s*:\s*/i, "").trim();
  if (!t || BOILERPLATE.some((re) => re.test(t))) return "";
  return t;
}

/** @param {Array} eventsOldestFirst eventos ordenados del más antiguo al más reciente */
export function deriveChatState(eventsOldestFirst) {
  const thoughts = [];
  const milestones = [];
  const agyActivity = [];
  let agyToolsEnabled = null;
  const running = new Map(); // nodos de workflow empezados y aún sin terminar
  let currentThought = '';
  let finalAnswer = null;
  let completed = false;

  for (const ev of eventsOldestFirst) {
    const payload = ev.payload || {};
    if (ev.type === 'action.proposed') {
      const stepNum = payload.step || thoughts.length + 1;
      const rationale = cleanThought(payload.thought_rationale || payload.detail);
      if (rationale) currentThought = rationale;
      thoughts.push({
        step: stepNum,
        nodeId: ev.node_id || null,
        tool: payload.tool && payload.tool !== 'action' ? payload.tool : payload.operation || 'acción',
        operation: payload.operation || `${stepNum}. ${payload.tool || 'acción'}`,
        thought: rationale || (payload.tool ? `Paso ${stepNum}: Proponiendo ${payload.tool}` : `Paso ${stepNum}: Proponiendo acción`),
        verdict: 'PENDING',
        source: payload.source || 'LLM',
        agentName: payload.workflow_node?.agent_name || null,
        nodeName: payload.workflow_node?.node_name || null,
      });
    } else if ((ev.type || ev.event_type) === 'agy.tools_enabled') {
      agyToolsEnabled = payload;
    } else if ((ev.type || ev.event_type) === 'agy.tool_used') {
      agyActivity.push({
        key: ev.seq || ev.sequence || ev.event_id || `agy-${agyActivity.length + 1}`,
        step: payload.step || 1,
        tools: Array.isArray(payload.tools) ? payload.tools : [],
        denied: Number(payload.denied) || 0,
      });
    } else if (ev.type === 'workflow.node_started') {
      running.set(`${payload.node_id}#${payload.iteration}`, payload);
    } else if (ev.type === 'workflow.node_completed') {
      running.delete(`${payload.node_id}#${payload.iteration}`);
      milestones.push({
        key: ev.event_id || `${payload.node_id}-${payload.iteration}`,
        nodeName: payload.node_name || payload.node_id,
        agentName: payload.agent_name,
        agentRole: payload.agent_role,
        iteration: payload.iteration,
        steps: payload.steps,
        summary: payload.summary || '',
      });
    } else if (ev.type === 'provider.evaluated' && thoughts.length > 0) {
      const last = thoughts[thoughts.length - 1];
      last.score = payload.score;
      last.verdict = payload.verdict || last.verdict;
      last.provider = payload.provider_name;
    } else if (ev.type === 'policy.decided' && thoughts.length > 0) {
      const last = thoughts[thoughts.length - 1];
      last.verdict = payload.status || last.verdict;
      last.reason = payload.reason_code;
    } else if (ev.type === 'execution.completed' && thoughts.length > 0) {
      const last = thoughts[thoughts.length - 1];
      last.executionOutput = payload.output;
      last.executionTimeMs = payload.execution_time_ms;
    } else if (ev.type === 'intervention.applied' && thoughts.length > 0) {
      const last = thoughts[thoughts.length - 1];
      last.verdict = payload.intervention || 'BACKTRACK';
      last.interventionMessage = payload.message;
    } else if (ev.type === 'approval.completed') {
      const target = thoughts.find((t) => t.nodeId && t.nodeId === ev.node_id) || [...thoughts].reverse().find((t) => String(t.verdict).toUpperCase() === 'REVIEW');
      if (target) target.verdict = payload.approved ? 'ALLOW' : 'BLOCK';
    } else if (ev.type === 'decision.pruned') {
      const target = thoughts.find((t) => t.nodeId && t.nodeId === ev.node_id) || thoughts[thoughts.length - 1];
      if (target) {
        target.verdict = 'BACKTRACK';
        if (!target.interventionMessage && payload.reason) target.interventionMessage = payload.reason;
      }
    } else if (ev.type === 'session.completed') {
      completed = true;
      if (payload.summary) finalAnswer = payload.summary;
    }
  }

  return {
    thoughts,
    milestones,
    agyToolsEnabled,
    agyActivity,
    activeNode: [...running.values()].pop() || null,
    currentThought,
    finalAnswer,
    completed,
  };
}

/** Mensajes del chat de una sesión reconstruidos desde el backend: la tarea y la respuesta del agente. */
export function rebuildChatFromSession({ goal, events, finalAnswer, createdAt }) {
  const state = deriveChatState(events);
  const time = createdAt ? new Date(createdAt).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : 'Histórico';
  const messages = [];
  if (goal) messages.push({ id: `rebuilt-user-${createdAt || goal.length}`, role: 'user', text: goal, time });
  if (state.thoughts.length > 0 || state.agyActivity.length > 0 || state.finalAnswer || finalAnswer) {
    messages.push({
      id: `rebuilt-assistant-${createdAt || goal?.length || 0}`,
      role: 'assistant',
      status: 'completed',
      time,
      thoughts: state.thoughts,
      milestones: state.milestones,
      agyToolsEnabled: state.agyToolsEnabled,
      agyActivity: state.agyActivity,
      currentThought: state.currentThought,
      finalAnswer: state.finalAnswer || finalAnswer || null,
    });
  }
  return messages;
}
