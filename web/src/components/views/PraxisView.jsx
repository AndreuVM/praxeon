import React, { useCallback, useEffect, useState } from 'react';
import {
  Bot,
  CalendarClock,
  ExternalLink,
  History,
  Pause,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  Shield,
  Trash2,
  X,
} from 'lucide-react';
import * as api from '../../services/api';
import { PROVIDERS, REASONING_LEVELS } from '../../utils/modelCatalog';
import ModelPicker from '../ModelPicker';
import { confirmDialog, notify } from '../Dialogs';
import { Chip, EmptyState, ViewHeader, ViewPage } from '../ui';

const RUN_STATUS_TONE = {
  running: 'accent',
  completed: 'ok',
  failed: 'bad',
  cancelled: 'neutral',
  timed_out: 'warn',
};

const RUN_STATUS_LABEL = {
  running: 'En curso',
  completed: 'Completada',
  failed: 'Error',
  cancelled: 'Cancelada',
  timed_out: 'Tiempo agotado',
};

const TRIGGER_LABEL = {
  schedule: 'Programado',
  manual: 'Manual',
  agent: 'Agente (chat)',
  misfire: 'Recuperado',
};

function defaultOnceLocalInput() {
  const dt = new Date(Date.now() + 60 * 60 * 1000);
  const pad = (n) => String(n).padStart(2, '0');
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
}

function formatWhen(iso) {
  if (!iso) return '—';
  try {
    return new Date(iso).toLocaleString('es-ES', {
      day: '2-digit',
      month: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
    });
  } catch {
    return String(iso);
  }
}

function deriveFormPresetFromSchedule(sched) {
  if (!sched) {
    return { mode: 'daily', time: '09:00', intervalValue: 30, intervalUnit: 'minutes', onceAt: defaultOnceLocalInput(), cron: '0 9 * * *', misfirePolicy: 'skip' };
  }
  const misfirePolicy = sched.misfire_policy || 'skip';
  if (sched.kind === 'interval') {
    const sec = Number(sched.interval_seconds || 1800);
    if (sec >= 3600 && sec % 3600 === 0) {
      return { mode: 'interval', time: '09:00', intervalValue: Math.max(1, sec / 3600), intervalUnit: 'hours', onceAt: defaultOnceLocalInput(), cron: '0 9 * * *', misfirePolicy };
    }
    return { mode: 'interval', time: '09:00', intervalValue: Math.max(1, Math.round(sec / 60)), intervalUnit: 'minutes', onceAt: defaultOnceLocalInput(), cron: '0 9 * * *', misfirePolicy };
  }
  if (sched.kind === 'once') {
    let onceAt = defaultOnceLocalInput();
    if (sched.run_at) {
      const dt = new Date(sched.run_at);
      if (!Number.isNaN(dt.getTime())) {
        const pad = (n) => String(n).padStart(2, '0');
        onceAt = `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
      }
    }
    return { mode: 'once', time: '09:00', intervalValue: 30, intervalUnit: 'minutes', onceAt, cron: '0 9 * * *', misfirePolicy };
  }
  const rawCron = String(sched.cron || '0 9 * * *').trim();
  const dailyMatch = rawCron.match(/^(\d{1,2})\s+(\d{1,2})\s+\*\s+\*\s+\*$/);
  if (dailyMatch) {
    const time = `${dailyMatch[2].padStart(2, '0')}:${dailyMatch[1].padStart(2, '0')}`;
    return { mode: 'daily', time, intervalValue: 30, intervalUnit: 'minutes', onceAt: defaultOnceLocalInput(), cron: rawCron, misfirePolicy };
  }
  const wdMatch = rawCron.match(/^(\d{1,2})\s+(\d{1,2})\s+\*\s+\*\s+1-5$/);
  if (wdMatch) {
    const time = `${wdMatch[2].padStart(2, '0')}:${wdMatch[1].padStart(2, '0')}`;
    return { mode: 'weekdays', time, intervalValue: 30, intervalUnit: 'minutes', onceAt: defaultOnceLocalInput(), cron: rawCron, misfirePolicy };
  }
  return { mode: 'cron', time: '09:00', intervalValue: 30, intervalUnit: 'minutes', onceAt: defaultOnceLocalInput(), cron: rawCron, misfirePolicy };
}

function buildSchedulePayload(form) {
  const misfire_policy = form.misfirePolicy || 'skip';
  if (form.scheduleMode === 'daily' || form.scheduleMode === 'weekdays') {
    const [hhRaw, mmRaw] = String(form.time || '09:00').split(':');
    const hh = Math.max(0, Math.min(23, Number(hhRaw || 9)));
    const mm = Math.max(0, Math.min(59, Number(mmRaw || 0)));
    const dow = form.scheduleMode === 'weekdays' ? '1-5' : '*';
    return { kind: 'cron', cron: `${mm} ${hh} * * ${dow}`, timezone: 'local', misfire_policy };
  }
  if (form.scheduleMode === 'interval') {
    const raw = Math.max(1, Number(form.intervalValue || 1));
    const mult = form.intervalUnit === 'hours' ? 3600 : 60;
    return { kind: 'interval', interval_seconds: Math.max(60, Math.round(raw * mult)), timezone: 'local', misfire_policy };
  }
  if (form.scheduleMode === 'once') {
    const dt = new Date(form.onceAt);
    const iso = Number.isNaN(dt.getTime()) ? String(form.onceAt || '') : dt.toISOString();
    return { kind: 'once', run_at: iso, timezone: 'local', misfire_policy };
  }
  return { kind: 'cron', cron: String(form.cron || '').trim(), timezone: 'local', misfire_policy };
}

function createEmptyForm(workspacePath = '') {
  return {
    name: '',
    description: '',
    prompt: '',
    workspace_root: workspacePath || '',
    scheduleMode: 'daily',
    time: '09:00',
    intervalValue: 30,
    intervalUnit: 'minutes',
    onceAt: defaultOnceLocalInput(),
    cron: '0 9 * * *',
    misfirePolicy: 'skip',
    llm_provider: 'agy',
    llm_model: '',
    reasoning_level: '',
    execution_mode: 'local_restricted',
    max_steps: 20,
    review_policy: 'pause_and_notify',
    approval_timeout_minutes: 30,
    memory_enabled: true,
    notify_policy: 'always',
    enabled: true,
    clear_memory: false,
  };
}

export default function PraxisView({ workspace = null, onSelectSession = null }) {
  const [bots, setBots] = useState([]);
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState('');
  const [editingBot, setEditingBot] = useState(null); // null = cerrado, 'new' = nuevo, objeto = editar
  const [form, setForm] = useState(() => createEmptyForm(workspace?.path || ''));
  const [saving, setSaving] = useState(false);
  const [historyBot, setHistoryBot] = useState(null);
  const [runs, setRuns] = useState([]);
  const [runsLoading, setRunsLoading] = useState(false);
  const [filterWorkspaceOnly, setFilterWorkspaceOnly] = useState(false);

  const loadBots = useCallback(async () => {
    setLoading(true);
    try {
      const list = await api.fetchPraxisBots({
        workspace: filterWorkspaceOnly && workspace?.path ? workspace.path : null,
      });
      setBots(Array.isArray(list) ? list : []);
    } catch (err) {
      notify(err?.message || 'No se pudieron cargar los bots Praxis.');
    } finally {
      setLoading(false);
    }
  }, [filterWorkspaceOnly, workspace?.path]);

  useEffect(() => {
    loadBots();
  }, [loadBots]);

  // Refresco ligero cuando hay algún bot en curso
  useEffect(() => {
    if (!bots.some((b) => b.is_running || b.last_run_status === 'running')) return undefined;
    const id = setInterval(loadBots, 4000);
    return () => clearInterval(id);
  }, [bots, loadBots]);

  const openCreate = () => {
    setForm(createEmptyForm(workspace?.path || ''));
    setEditingBot('new');
  };

  const openEdit = (bot) => {
    const preset = deriveFormPresetFromSchedule(bot.schedule);
    setForm({
      name: bot.name || '',
      description: bot.description || '',
      prompt: bot.prompt || '',
      workspace_root: bot.workspace_root || workspace?.path || '',
      scheduleMode: preset.mode,
      time: preset.time,
      intervalValue: preset.intervalValue,
      intervalUnit: preset.intervalUnit,
      onceAt: preset.onceAt,
      cron: preset.cron,
      misfirePolicy: preset.misfirePolicy,
      llm_provider: bot.llm_provider || 'agy',
      llm_model: bot.llm_model || '',
      reasoning_level: bot.reasoning_level || '',
      execution_mode: bot.execution_mode || 'local_restricted',
      max_steps: bot.max_steps ?? 20,
      review_policy: bot.review_policy || 'pause_and_notify',
      approval_timeout_minutes: Math.max(1, Math.round((bot.approval_timeout_seconds || 1800) / 60)),
      memory_enabled: bot.memory_enabled !== false,
      notify_policy: bot.notify_policy || 'always',
      enabled: bot.enabled !== false,
      clear_memory: false,
    });
    setEditingBot(bot);
  };

  const openHistory = async (bot) => {
    setHistoryBot(bot);
    setRunsLoading(true);
    try {
      const list = await api.fetchPraxisRuns(bot.bot_id, 30);
      setRuns(Array.isArray(list) ? list : []);
    } catch (err) {
      notify(err?.message || 'No se pudo cargar el historial.');
    } finally {
      setRunsLoading(false);
    }
  };

  const handleSave = async (e) => {
    e.preventDefault();
    if (!form.name.trim() || !form.prompt.trim()) {
      notify('El nombre y el prompt son obligatorios.');
      return;
    }

    let fullAccessConfirmed = false;
    const elevatingToFa =
      form.execution_mode === 'full_access' &&
      (editingBot === 'new' || editingBot?.execution_mode !== 'full_access');
    if (elevatingToFa) {
      const ok = await confirmDialog(
        'Este bot Praxis correrá en modo FULL ACCESS sin aislamiento de sandbox. ¿Confirmas explícitamente habilitar Full Access para sus ejecuciones programadas?',
        { title: 'Confirmar Full Access en Praxis', confirmLabel: 'Sí, habilitar Full Access', danger: true },
      );
      if (!ok) return;
      fullAccessConfirmed = true;
    }

    const payload = {
      name: form.name.trim(),
      description: form.description.trim(),
      prompt: form.prompt.trim(),
      workspace_root: form.workspace_root.trim() || workspace?.path || undefined,
      schedule: buildSchedulePayload(form),
      enabled: Boolean(form.enabled),
      llm_provider: form.llm_provider,
      llm_model: form.llm_model.trim() || null,
      reasoning_level: form.reasoning_level || null,
      execution_mode: form.execution_mode,
      full_access_confirmed: fullAccessConfirmed,
      max_steps: Number(form.max_steps || 20),
      review_policy: form.review_policy,
      approval_timeout_seconds: Math.max(60, Number(form.approval_timeout_minutes || 30) * 60),
      memory_enabled: Boolean(form.memory_enabled),
      notify_policy: form.notify_policy,
      ...(editingBot !== 'new' && form.clear_memory ? { clear_memory: true } : {}),
    };

    setSaving(true);
    try {
      if (editingBot === 'new') {
        await api.createPraxisBot(payload);
        notify(`Bot Praxis «${payload.name}» creado.`, { tone: 'info' });
      } else {
        await api.updatePraxisBot(editingBot.bot_id, payload);
        notify(`Bot Praxis «${payload.name}» actualizado.`, { tone: 'info' });
      }
      setEditingBot(null);
      await loadBots();
    } catch (err) {
      notify(err?.message || 'No se pudo guardar el bot Praxis.');
    } finally {
      setSaving(false);
    }
  };

  const handleToggle = async (bot) => {
    setBusyId(bot.bot_id);
    try {
      await api.togglePraxisBot(bot.bot_id, !bot.enabled);
      notify(bot.enabled ? `Praxis «${bot.name}» pausado.` : `Praxis «${bot.name}» reactivado.`, { tone: 'info' });
      await loadBots();
    } catch (err) {
      notify(err?.message || 'No se pudo cambiar el estado del bot.');
    } finally {
      setBusyId('');
    }
  };

  const handleRunNow = async (bot) => {
    setBusyId(bot.bot_id);
    try {
      const run = await api.runPraxisBotNow(bot.bot_id);
      notify(`Praxis «${bot.name}» lanzado (${run.session_id || run.run_id}).`, { tone: 'info' });
      await loadBots();
      if (historyBot?.bot_id === bot.bot_id) {
        openHistory(bot);
      }
    } catch (err) {
      notify(err?.message || 'No se pudo iniciar la ejecución.');
    } finally {
      setBusyId('');
    }
  };

  const handleDelete = async (bot) => {
    const ok = await confirmDialog(
      `¿Eliminar el bot Praxis «${bot.name}» y todo su historial de ejecuciones?`,
      { title: 'Eliminar Praxis', confirmLabel: 'Eliminar', danger: true },
    );
    if (!ok) return;
    setBusyId(bot.bot_id);
    try {
      await api.deletePraxisBot(bot.bot_id);
      if (historyBot?.bot_id === bot.bot_id) setHistoryBot(null);
      notify(`Praxis «${bot.name}» eliminado.`, { tone: 'info' });
      await loadBots();
    } catch (err) {
      notify(err?.message || 'No se pudo eliminar el bot.');
    } finally {
      setBusyId('');
    }
  };

  const fieldStyle = {
    width: '100%',
    background: 'var(--bg)',
    border: '1px solid var(--line)',
    borderRadius: '8px',
    padding: '7px 10px',
    color: 'var(--text)',
    fontSize: '12.5px',
    outline: 'none',
  };
  const labelStyle = { display: 'block', fontSize: '11.5px', color: 'var(--muted)', marginBottom: '4px' };

  return (
    <ViewPage>
      <ViewHeader
        title="Praxis · Bots programables"
        description="Agentes programados bajo supervisión PRAXEON. Pueden crearse aquí o ser propuestos por tus agentes en el chat (siempre con tu confirmación)."
        actions={
          <div style={{ display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap' }}>
            {workspace?.path && (
              <label style={{ display: 'inline-flex', alignItems: 'center', gap: '6px', fontSize: '12px', color: 'var(--muted)', cursor: 'pointer' }}>
                <input
                  type="checkbox"
                  checked={filterWorkspaceOnly}
                  onChange={(e) => setFilterWorkspaceOnly(e.target.checked)}
                />
                Solo workspace actual
              </label>
            )}
            <button type="button" onClick={loadBots} disabled={loading} className="btn btn-secondary">
              <RefreshCw size={13} className={loading ? 'spin' : ''} />
              Actualizar
            </button>
            <button type="button" onClick={openCreate} className="btn btn-primary">
              <Plus size={13} />
              Nuevo Praxis
            </button>
          </div>
        }
      />

      {editingBot && (
        <form
          onSubmit={handleSave}
          style={{
            background: 'var(--surface)',
            border: '1px solid var(--line)',
            borderRadius: 'var(--r-card)',
            padding: '18px 20px',
            display: 'flex',
            flexDirection: 'column',
            gap: '14px',
          }}
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
            <h2 style={{ fontSize: 'var(--fs-chat)', fontWeight: 600 }}>
              {editingBot === 'new' ? 'Crear bot Praxis' : `Editar Praxis · ${editingBot.name}`}
            </h2>
            <button type="button" onClick={() => setEditingBot(null)} className="btn btn-secondary" style={{ padding: '4px 8px' }}>
              <X size={13} />
            </button>
          </div>

          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: '12px' }}>
            <div>
              <label style={labelStyle}>Nombre</label>
              <input
                type="text"
                required
                value={form.name}
                onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
                placeholder="Ej. Auditoría diaria de tests"
                style={fieldStyle}
              />
            </div>
            <div>
              <label style={labelStyle}>Descripción breve (opcional)</label>
              <input
                type="text"
                value={form.description}
                onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))}
                placeholder="Qué revisa o mantiene este bot"
                style={fieldStyle}
              />
            </div>
            <div>
              <label style={labelStyle}>Workspace</label>
              <input
                type="text"
                value={form.workspace_root}
                onChange={(e) => setForm((f) => ({ ...f, workspace_root: e.target.value }))}
                placeholder={workspace?.path || 'Ruta del workspace'}
                style={fieldStyle}
              />
            </div>
          </div>

          <div>
            <label style={labelStyle}>Tarea / Prompt del agente</label>
            <textarea
              required
              rows={3}
              value={form.prompt}
              onChange={(e) => setForm((f) => ({ ...f, prompt: e.target.value }))}
              placeholder="Ej. Revisa git status, ejecuta pytest y avísame con un resumen claro si algo falla o hay pendientes."
              style={{ ...fieldStyle, resize: 'vertical', fontFamily: 'inherit' }}
            />
          </div>

          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))', gap: '12px', padding: '12px', background: 'var(--bg)', borderRadius: '8px', border: '1px solid var(--line)' }}>
            <div>
              <label style={labelStyle}>Programación</label>
              <select
                value={form.scheduleMode}
                onChange={(e) => setForm((f) => ({ ...f, scheduleMode: e.target.value }))}
                style={fieldStyle}
              >
                <option value="daily">Todos los días</option>
                <option value="weekdays">Lunes a viernes</option>
                <option value="interval">Cada X tiempo</option>
                <option value="once">Una sola vez</option>
                <option value="cron">Cron avanzado (5 campos)</option>
              </select>
            </div>

            {(form.scheduleMode === 'daily' || form.scheduleMode === 'weekdays') && (
              <div>
                <label style={labelStyle}>Hora local</label>
                <input
                  type="time"
                  value={form.time}
                  onChange={(e) => setForm((f) => ({ ...f, time: e.target.value }))}
                  style={fieldStyle}
                />
              </div>
            )}

            {form.scheduleMode === 'interval' && (
              <>
                <div>
                  <label style={labelStyle}>Cada</label>
                  <input
                    type="number"
                    min={1}
                    value={form.intervalValue}
                    onChange={(e) => setForm((f) => ({ ...f, intervalValue: e.target.value }))}
                    style={fieldStyle}
                  />
                </div>
                <div>
                  <label style={labelStyle}>Unidad</label>
                  <select
                    value={form.intervalUnit}
                    onChange={(e) => setForm((f) => ({ ...f, intervalUnit: e.target.value }))}
                    style={fieldStyle}
                  >
                    <option value="minutes">Minutos (mín. 1)</option>
                    <option value="hours">Horas</option>
                  </select>
                </div>
              </>
            )}

            {form.scheduleMode === 'once' && (
              <div>
                <label style={labelStyle}>Fecha y hora</label>
                <input
                  type="datetime-local"
                  value={form.onceAt}
                  onChange={(e) => setForm((f) => ({ ...f, onceAt: e.target.value }))}
                  style={fieldStyle}
                />
              </div>
            )}

            {form.scheduleMode === 'cron' && (
              <div>
                <label style={labelStyle}>Expresión cron (min hora día mes sem)</label>
                <input
                  type="text"
                  value={form.cron}
                  onChange={(e) => setForm((f) => ({ ...f, cron: e.target.value }))}
                  placeholder="0 9 * * 1-5"
                  style={{ ...fieldStyle, fontFamily: 'var(--font-mono)' }}
                />
              </div>
            )}

            <div>
              <label style={labelStyle}>Si el PC estaba apagado</label>
              <select
                value={form.misfirePolicy}
                onChange={(e) => setForm((f) => ({ ...f, misfirePolicy: e.target.value }))}
                style={fieldStyle}
              >
                <option value="skip">Saltar hasta la siguiente hora</option>
                <option value="run_once">Ejecutar una vez al arrancar</option>
              </select>
            </div>
          </div>

          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(190px, 1fr))', gap: '12px' }}>
            <div>
              <label style={labelStyle}>Proveedor LLM</label>
              <select
                value={form.llm_provider}
                onChange={(e) => setForm((f) => ({ ...f, llm_provider: e.target.value, llm_model: '' }))}
                style={fieldStyle}
              >
                {PROVIDERS.map((p) => (
                  <option key={p.value} value={p.value}>{p.label}</option>
                ))}
              </select>
            </div>

            <div>
              <ModelPicker
                provider={form.llm_provider}
                value={form.llm_model}
                onChange={(m) => setForm((f) => ({ ...f, llm_model: m }))}
              />
            </div>

            <div>
              <label style={labelStyle}>Razonamiento</label>
              <select
                value={form.reasoning_level}
                onChange={(e) => setForm((f) => ({ ...f, reasoning_level: e.target.value }))}
                style={fieldStyle}
              >
                {REASONING_LEVELS.map((r) => (
                  <option key={r.value || 'def'} value={r.value}>{r.label}</option>
                ))}
              </select>
            </div>

            <div>
              <label style={labelStyle}>Modo de ejecución</label>
              <select
                value={form.execution_mode}
                onChange={(e) => setForm((f) => ({ ...f, execution_mode: e.target.value }))}
                style={fieldStyle}
              >
                <option value="local_restricted">Sandbox local (recomendado)</option>
                <option value="container">Contenedor aislado</option>
                <option value="full_access">Full Access (sin sandbox)</option>
              </select>
            </div>

            <div>
              <label style={labelStyle}>Ante acciones REVIEW</label>
              <select
                value={form.review_policy}
                onChange={(e) => setForm((f) => ({ ...f, review_policy: e.target.value }))}
                style={fieldStyle}
              >
                <option value="pause_and_notify">Pausar y avisar (escritorio + móvil)</option>
                <option value="strict_preapproved">Estricto (solo reglas preaprobadas)</option>
              </select>
            </div>

            {form.review_policy === 'pause_and_notify' && (
              <div>
                <label style={labelStyle}>Espera máxima aprobación (min)</label>
                <input
                  type="number"
                  min={1}
                  max={1440}
                  value={form.approval_timeout_minutes}
                  onChange={(e) => setForm((f) => ({ ...f, approval_timeout_minutes: e.target.value }))}
                  style={fieldStyle}
                />
              </div>
            )}

            <div>
              <label style={labelStyle}>Notificaciones</label>
              <select
                value={form.notify_policy}
                onChange={(e) => setForm((f) => ({ ...f, notify_policy: e.target.value }))}
                style={fieldStyle}
              >
                <option value="always">Siempre al terminar o fallar</option>
                <option value="on_error">Solo si falla</option>
                <option value="silent">Silencioso (solo historial)</option>
              </select>
            </div>

            <div>
              <label style={labelStyle}>Límite de pasos</label>
              <input
                type="number"
                min={1}
                max={100}
                value={form.max_steps}
                onChange={(e) => setForm((f) => ({ ...f, max_steps: e.target.value }))}
                style={fieldStyle}
              />
            </div>
          </div>

          <div style={{ display: 'flex', gap: '16px', flexWrap: 'wrap', alignItems: 'center', fontSize: '12.5px' }}>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: '6px', cursor: 'pointer' }}>
              <input
                type="checkbox"
                checked={form.memory_enabled}
                onChange={(e) => setForm((f) => ({ ...f, memory_enabled: e.target.checked }))}
              />
              Recordar el resumen de la última ejecución entre corridas
            </label>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: '6px', cursor: 'pointer' }}>
              <input
                type="checkbox"
                checked={form.enabled}
                onChange={(e) => setForm((f) => ({ ...f, enabled: e.target.checked }))}
              />
              Activo al guardar
            </label>
            {editingBot !== 'new' && editingBot?.last_memory && (
              <label style={{ display: 'inline-flex', alignItems: 'center', gap: '6px', cursor: 'pointer', color: 'var(--warn)' }}>
                <input
                  type="checkbox"
                  checked={form.clear_memory}
                  onChange={(e) => setForm((f) => ({ ...f, clear_memory: e.target.checked }))}
                />
                Limpiar memoria guardada
              </label>
            )}
          </div>

          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '8px' }}>
            <button type="button" onClick={() => setEditingBot(null)} className="btn btn-secondary">Cancelar</button>
            <button type="submit" disabled={saving} className="btn btn-primary">
              {saving ? 'Guardando…' : editingBot === 'new' ? 'Crear Praxis' : 'Guardar cambios'}
            </button>
          </div>
        </form>
      )}

      {!loading && bots.length === 0 ? (
        <EmptyState
          icon={CalendarClock}
          title="Todavía no hay bots Praxis"
          description="Crea uno con el botón «Nuevo Praxis» o pídele directamente a un agente en el chat que programe uno por ti (te pedirá confirmación antes de crearlo)."
        />
      ) : (
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(340px, 1fr))', gap: '14px' }}>
          {bots.map((bot) => {
            const busy = busyId === bot.bot_id;
            const statusTone = bot.is_running ? 'accent' : bot.enabled ? 'ok' : 'neutral';
            const statusText = bot.is_running ? 'Ejecutando' : bot.enabled ? 'Activo' : 'Pausado';
            return (
              <div
                key={bot.bot_id}
                style={{
                  background: 'var(--surface)',
                  border: '1px solid var(--line)',
                  borderRadius: 'var(--r-card)',
                  padding: '16px 18px',
                  display: 'flex',
                  flexDirection: 'column',
                  gap: '10px',
                }}
              >
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: '10px' }}>
                  <div style={{ minWidth: 0 }}>
                    <h3 style={{ fontSize: 'var(--fs-ui)', fontWeight: 600, display: 'flex', alignItems: 'center', gap: '6px' }}>
                      <CalendarClock size={15} />
                      <span>{bot.name}</span>
                    </h3>
                    <div style={{ fontSize: 'var(--fs-secondary)', color: 'var(--muted)', marginTop: '2px' }}>
                      {bot.schedule_label || bot.schedule?.kind}
                      {' · '}
                      <code>{bot.llm_provider}{bot.llm_model ? `/${bot.llm_model}` : ''}</code>
                    </div>
                  </div>
                  <Chip tone={statusTone}>{statusText}</Chip>
                </div>

                <p style={{ fontSize: '12.5px', color: 'var(--text)', lineHeight: 1.4, margin: 0, display: '-webkit-box', WebkitLineClamp: 3, WebkitBoxOrient: 'vertical', overflow: 'hidden' }}>
                  {bot.prompt}
                </p>

                <div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px' }}>
                  <Chip tone={bot.review_policy === 'strict_preapproved' ? 'warn' : 'neutral'}>
                    <Shield size={10} style={{ marginRight: 3 }} />
                    {bot.review_policy === 'strict_preapproved' ? 'Estricto preaprobado' : 'Pausar + aviso'}
                  </Chip>
                  {bot.memory_enabled && <Chip tone="neutral">Con memoria</Chip>}
                  {bot.created_by === 'agent_chat' && (
                    <Chip tone="accent">
                      <Bot size={10} style={{ marginRight: 3 }} />
                      Propuesto por agente
                    </Chip>
                  )}
                </div>

                <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '8px', fontSize: '11.5px', color: 'var(--muted)', borderTop: '1px solid var(--line)', paddingTop: '8px' }}>
                  <div>
                    <div>Próxima ejecución</div>
                    <div style={{ color: 'var(--text)', fontFamily: 'var(--font-mono)' }}>{formatWhen(bot.next_run_at)}</div>
                  </div>
                  <div>
                    <div>Última corrida ({bot.run_count || 0})</div>
                    <div style={{ color: 'var(--text)', fontFamily: 'var(--font-mono)' }}>
                      {bot.last_run_at ? `${formatWhen(bot.last_run_at)} · ${RUN_STATUS_LABEL[bot.last_run_status] || bot.last_run_status || ''}` : 'Sin ejecuciones'}
                    </div>
                  </div>
                </div>

                {bot.last_run_summary && (
                  <div style={{ fontSize: '11.5px', color: 'var(--muted)', background: 'var(--bg)', borderRadius: '6px', padding: '6px 8px', border: '1px solid var(--line)' }}>
                    {bot.last_run_summary.slice(0, 220)}{bot.last_run_summary.length > 220 ? '…' : ''}
                  </div>
                )}

                <div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px', borderTop: '1px solid var(--line)', paddingTop: '10px' }}>
                  <button type="button" onClick={() => handleRunNow(bot)} disabled={busy || bot.is_running} className="btn btn-primary" style={{ padding: '4px 10px', fontSize: '11.5px' }}>
                    <Play size={11} /> Ejecutar ahora
                  </button>
                  <button type="button" onClick={() => handleToggle(bot)} disabled={busy} className="btn btn-secondary" style={{ padding: '4px 9px', fontSize: '11.5px' }}>
                    {bot.enabled ? <><Pause size={11} /> Pausar</> : <><Play size={11} /> Reanudar</>}
                  </button>
                  <button type="button" onClick={() => openHistory(bot)} className="btn btn-secondary" style={{ padding: '4px 9px', fontSize: '11.5px' }}>
                    <History size={11} /> Historial
                  </button>
                  {bot.last_session_id && onSelectSession && (
                    <button type="button" onClick={() => onSelectSession(bot.last_session_id)} className="btn btn-secondary" style={{ padding: '4px 9px', fontSize: '11.5px' }}>
                      <ExternalLink size={11} /> Sesión
                    </button>
                  )}
                  <button type="button" onClick={() => openEdit(bot)} className="btn btn-secondary" style={{ padding: '4px 8px', fontSize: '11.5px' }} title="Editar">
                    <Pencil size={11} />
                  </button>
                  <button type="button" onClick={() => handleDelete(bot)} disabled={busy} className="btn btn-secondary" style={{ padding: '4px 8px', fontSize: '11.5px', color: 'var(--bad)' }} title="Eliminar">
                    <Trash2 size={11} />
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {historyBot && (
        <section
          style={{
            background: 'var(--surface)',
            border: '1px solid var(--line)',
            borderRadius: 'var(--r-card)',
            padding: '16px 18px',
            display: 'flex',
            flexDirection: 'column',
            gap: '10px',
          }}
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
            <h2 style={{ fontSize: 'var(--fs-chat)', fontWeight: 600 }}>
              Historial · {historyBot.name}
            </h2>
            <button type="button" onClick={() => setHistoryBot(null)} className="btn btn-secondary" style={{ padding: '4px 8px' }}>
              <X size={13} />
            </button>
          </div>

          {runsLoading ? (
            <div style={{ color: 'var(--muted)', fontSize: '12.5px' }}>Cargando historial…</div>
          ) : runs.length === 0 ? (
            <div style={{ color: 'var(--muted)', fontSize: '12.5px' }}>Este bot todavía no tiene ejecuciones registradas.</div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
              {runs.map((r) => (
                <div
                  key={r.run_id}
                  style={{
                    background: 'var(--bg)',
                    border: '1px solid var(--line)',
                    borderRadius: '8px',
                    padding: '10px 12px',
                    display: 'flex',
                    flexDirection: 'column',
                    gap: '6px',
                  }}
                >
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '8px', flexWrap: 'wrap' }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '8px', fontSize: '12px' }}>
                      <Chip tone={RUN_STATUS_TONE[r.status] || 'neutral'}>{RUN_STATUS_LABEL[r.status] || r.status}</Chip>
                      <span style={{ color: 'var(--muted)' }}>{TRIGGER_LABEL[r.trigger] || r.trigger}</span>
                      <span style={{ fontFamily: 'var(--font-mono)', fontSize: '11.5px' }}>{formatWhen(r.started_at)}</span>
                      {r.steps_count > 0 && <span style={{ color: 'var(--muted)' }}>{r.steps_count} pasos</span>}
                      {typeof r.cost_usd === 'number' && <span style={{ fontFamily: 'var(--font-mono)', color: 'var(--muted)' }}>${r.cost_usd.toFixed(4)}</span>}
                    </div>
                    {r.session_id && onSelectSession && (
                      <button type="button" onClick={() => onSelectSession(r.session_id)} className="btn btn-secondary" style={{ padding: '3px 8px', fontSize: '11px' }}>
                        <ExternalLink size={11} /> Ver sesión
                      </button>
                    )}
                  </div>
                  {(r.summary || r.error) && (
                    <div style={{ fontSize: '12px', color: r.error ? 'var(--bad)' : 'var(--muted)', whiteSpace: 'pre-wrap' }}>
                      {r.error || r.summary}
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
        </section>
      )}
    </ViewPage>
  );
}
